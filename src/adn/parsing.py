"""`parse`: витягує характеристики з поля опису (по одній, цикл до вичерпання рядків)."""

from __future__ import annotations

from dataclasses import dataclass

import polars as pl

from adn.config import INCLUDE_COLUMN, FieldSpec, MarketConfig
from adn.engine import (
    Asked,
    Catalog,
    Ledger,
    LoopOptions,
    StepCallback,
    StepEvent,
    ask,
    build_catalog,
)
from adn.llm import LLMClient
from adn.prompts import extract_system
from adn.rules import (
    EMPTY_VALUE,
    PatternError,
    ValuePatterns,
    check_pattern,
    clean_pattern,
    extract_values,
    has_digits,
    literal_pattern,
    match_mask,
    mixed_numbers,
)
from adn.schemas import ExtractAnswer, ResponseError


@dataclass(frozen=True)
class FieldStats:
    name: str
    filled: int  # рядків із значенням
    empty: int  # рядків, де значення немає за визначенням (value = null)
    undecided: int  # рядків, до яких не дійшов цикл (ліміт викликів / збій)
    patterns: int
    uniques: int


@dataclass(frozen=True)
class ParseResult:
    frame: pl.DataFrame  # той самий файл + колонка на кожну характеристику
    scope_rows: int  # рядків, що розбирались (include = true або без колонки include)
    stats: list[FieldStats]


def replay(catalog: Catalog, rules: list[tuple[str, str]]) -> Ledger:
    """Значення — чиста функція від patterns.yml: перший збіг (у порядку файлу) виграє."""
    ledger = Ledger(catalog)
    for pattern, value in rules:
        ledger.settle_values(extract_values(ledger.texts, pattern, value), weak=value == EMPTY_VALUE)
    return ledger


def parse_fields(
    frame: pl.DataFrame,
    column: str,
    config: MarketConfig,
    llm: LLMClient,
    patterns: ValuePatterns,
    options: LoopOptions,
    on_step: StepCallback | None = None,
    only: list[str] | None = None,
) -> ParseResult:
    specs = _select_specs(config, only)
    scope = include_scope(frame)
    catalog = build_catalog(frame, column, scope)

    out = frame
    stats: list[FieldStats] = []
    for spec in specs:
        _run_field(catalog, config, spec, llm, patterns, options, on_step)
        final = replay(catalog, patterns.rules(spec.name))
        out = _attach(out, catalog, final, spec.name)
        stats.append(_stats(spec, catalog, final, patterns))
    return ParseResult(frame=out, scope_rows=catalog.total_rows, stats=stats)


_TRUE_WORDS = ("true", "1", "yes", "y", "так", "include")


def include_scope(frame: pl.DataFrame) -> pl.Series | None:
    """Маска рядків для розбору за колонкою `include` (None — колонки немає).

    Колонка може бути булевою, або текстовою після Excel: true/1/так/yes/include.
    Якщо жодного рядка не позначено — це помилка, а не мовчазне «нічого робити»."""
    if INCLUDE_COLUMN not in frame.columns:
        return None
    column = frame[INCLUDE_COLUMN]
    if column.dtype == pl.Boolean:
        mask = column
    else:
        text = column.cast(pl.String).str.strip_chars().str.to_lowercase()
        mask = text.is_in(_TRUE_WORDS)
    mask = mask.fill_null(False)
    if not mask.any():
        raise ValueError(
            f"У колонці '{INCLUDE_COLUMN}' немає жодного рядка зі значенням true, тож розбирати нічого. "
            "Запустіть remove-redundant або приберіть колонку, щоб розбирались усі рядки."
        )
    return mask


def _select_specs(config: MarketConfig, only: list[str] | None) -> list[FieldSpec]:
    specs = config.field_specs()
    if not only:
        return specs
    by_name = {s.name.casefold(): s for s in specs}
    unknown = [n for n in only if n.casefold() not in by_name]
    if unknown:
        raise ValueError(
            f"Невідомі характеристики: {', '.join(unknown)}. У конфігу: {', '.join(config.fields)}"
        )
    wanted = {n.casefold() for n in only}
    return [s for s in specs if s.name.casefold() in wanted]


def _run_field(
    catalog: Catalog,
    config: MarketConfig,
    spec: FieldSpec,
    llm: LLMClient,
    patterns: ValuePatterns,
    options: LoopOptions,
    on_step: StepCallback | None,
) -> None:
    ledger = replay(catalog, patterns.rules(spec.name))
    system = extract_system(config, spec)
    start_calls = llm.usage.calls

    while (idx := ledger.pick(options.pick)) is not None:
        if llm.usage.calls - start_calls >= options.max_calls:
            break
        text = ledger.texts[idx]
        known = (
            [v for v in patterns.data.get(spec.name, {}) if v != EMPTY_VALUE] if not spec.is_closed else []
        )
        asked: Asked[tuple[str, str]] = ask(
            llm,
            system=system,
            text=text,
            similar=ledger.similar(idx, options.examples),
            schema=ExtractAnswer,
            validate=lambda a, t=text, s=spec: _validate(a, t, s, ledger),
            retries=options.retries,
            known_values=known,
        )
        rule, kind, note = asked.answer, "value", ""
        if rule is None:
            rule = _fallback(asked.partial, text, spec)
            if rule:
                kind, note = "fallback", f"патерн відхилено ({asked.error}); збережено точний збіг"
            else:
                # Патерн не знайдено: точний збіг повного рядка з порожнім значенням
                rule = (literal_pattern(text), EMPTY_VALUE)
                kind, note = "fallback", f"патерн не знайдено ({asked.error}); точний збіг, значення порожнє"

        pattern, value = rule
        patterns.add(spec.name, value, pattern)
        newly = ledger.settle_values(
            extract_values(ledger.texts, pattern, value), weak=value == EMPTY_VALUE
        )
        _emit(on_step, llm, ledger, spec, kind, pattern, value, newly, note)


def normalize_value(raw: str | None, spec: FieldSpec) -> str:
    """Значення приводиться до канонічного (закритий перелік) або лишається рядком."""
    if raw is None or not raw.strip():
        return EMPTY_VALUE
    if not spec.is_closed:
        return raw.strip()
    chosen: set[str] = set()
    for part in (p.strip() for p in raw.split(";") if p.strip()):
        canonical = spec.canonical(part)
        if canonical is None:
            allowed = ", ".join(spec.values)
            raise ResponseError(f"value {part!r} відсутнє в дозволеному переліку: {allowed}")
        chosen.add(canonical)
    return "; ".join(v for v in spec.values if v in chosen)


def _validate(answer: ExtractAnswer, text: str, spec: FieldSpec, ledger: Ledger) -> tuple[str, str]:
    value = normalize_value(answer.value, spec)
    if value == EMPTY_VALUE:
        # «Немає значення» не узагальнюється: лише ідентичний (повний) рядок, патерн моделі ігнорується.
        return literal_pattern(text), value
    pattern = clean_pattern(answer.pattern)
    try:
        check_pattern(pattern)
    except PatternError as exc:
        raise ResponseError(str(exc)) from exc
    row = pl.Series([text])
    if not match_mask(row, pattern)[0]:
        raise ResponseError("pattern не збігається з наданим рядком (ROW)")
    if not spec.is_closed and value != EMPTY_VALUE and has_digits(value):
        mixed = mixed_numbers(ledger.texts, pattern)
        if mixed:
            shown = ", ".join(f"«{m}»" for m in mixed)
            raise ResponseError(
                f"pattern збігається з фрагментами з різними числами ({shown}), тож конкретне "
                f"значення {value!r} не підійде всім. Зафіксуй у pattern конкретне число для цього значення."
            )
    # Нове правило не повинно переписувати значення, які вже ухвалено (результат не залежить
    # від порядку патернів у файлі).
    clash = ledger.clashes(extract_values(ledger.texts, pattern, value))
    if clash:
        shown = "; ".join(f"«{row}»: було {old!r}, дало б {new!r}" for row, old, new in clash)
        raise ResponseError(
            f"pattern збігається з рядками, що вже мають інше значення — {shown}. "
            "Звузь pattern, щоб він їх не зачіпав."
        )
    return pattern, value


def _fallback(partial: object, text: str, spec: FieldSpec) -> tuple[str, str] | None:
    """Модель дала придатне значення, але не патерн: фіксуємо точний опис."""
    if not isinstance(partial, ExtractAnswer):
        return None
    try:
        value = normalize_value(partial.value, spec)
    except ResponseError:
        return None
    return literal_pattern(text), value


def _emit(
    on_step: StepCallback | None,
    llm: LLMClient,
    ledger: Ledger,
    spec: FieldSpec,
    kind: str,
    pattern: str,
    value: str | None,
    newly: tuple[int, int],
    note: str,
) -> None:
    if on_step is None:
        return
    on_step(
        StepEvent(
            task=spec.name,
            kind=kind,
            pattern=pattern,
            value=value,
            uniques=newly[0],
            rows=newly[1],
            remaining_rows=ledger.pending_rows(),
            total_rows=ledger.catalog.total_rows,
            calls=llm.usage.calls,
            cost=llm.cost(),
            note=note,
        )
    )


def _attach(frame: pl.DataFrame, catalog: Catalog, ledger: Ledger, name: str) -> pl.DataFrame:
    values = pl.DataFrame({"key": ledger.texts, "value": ledger.values})
    joined = catalog.keys.to_frame().join(values, on="key", how="left", maintain_order="left")
    column = joined.select(
        pl.when(pl.col("value") == EMPTY_VALUE).then(None).otherwise(pl.col("value")).alias(name)
    ).to_series()
    return frame.drop(name, strict=False).with_columns(column)


def _stats(spec: FieldSpec, catalog: Catalog, ledger: Ledger, patterns: ValuePatterns) -> FieldStats:
    settled = ledger.settled
    empty_mask = settled & (ledger.values == EMPTY_VALUE)
    counts = ledger.counts
    return FieldStats(
        name=spec.name,
        filled=int(counts.filter(settled & ~empty_mask).sum() or 0),
        empty=int(counts.filter(empty_mask).sum() or 0),
        undecided=int(counts.filter(~settled).sum() or 0),
        patterns=sum(len(p) for p in patterns.data.get(spec.name, {}).values()),
        uniques=len(catalog.texts),
    )
