"""`parse`: витягує характеристики з поля опису (по одній, цикл до вичерпання рядків)."""

from __future__ import annotations

import re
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
    full_pattern,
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


_TOKEN = re.compile(r"[\w/]+", re.UNICODE)

_NULL_RECHECK = (
    "value null: перевір опис ринку ще раз. Якщо в самому рядку є ознака, яку цей опис "
    "відносить до дозволеного значення, — поверни його. Не вгадуй. Якщо ознаки немає — знову поверни null."
)
_UNKNOWN_EVIDENCE = (
    "pattern збігається з фрагментом, якого немає серед ознак в описі ринку "
    "(слова опису і дозволені значення). Узагальнюй лише таку ознаку. "
    "Якщо в рядку немає ознаки — поверни null."
)


def _evidence_tokens(config: MarketConfig, spec: FieldSpec) -> set[str]:
    """Слова, якими опис ринку й перелік значень називають ознаку. Без ринкових винятків."""
    raw = " ".join((config.description, spec.hint, *spec.values)).casefold()
    return {token for token in _TOKEN.findall(raw) if len(token) >= 2}


def _evidence_supported(match: str, tokens: set[str]) -> bool:
    folded = match.casefold().strip()
    if not folded:
        return False
    if folded in tokens:
        return True
    parts = [part for part in _TOKEN.findall(folded) if len(part) >= 3 and not part.isdigit()]
    if not parts:
        return False
    long = [token for token in tokens if len(token) >= 3]
    return any(part == token or token.startswith(part) for part in parts for token in long)


def _matched_text(text: str, pattern: str) -> str:
    extracted = pl.Series([text]).str.extract(full_pattern(pattern), 0)
    return str(extracted[0] or "")


def replay(catalog: Catalog, rules: list[tuple[str, str]]) -> Ledger:
    """Значення — чиста функція від patterns.yml, порядок патернів нічого не вирішує.

    Рядок отримує конкретне значення лише коли збігається рівно одне. Немає збігу або
    кілька різних значень — рядок лишається невирішеним, його знову питають у LLM.
    Точний патерн повного рядка сильніший за загальний. Точне «значення немає» для повного
    рядка теж сильніше за загальний патерн: підтверджену відсутність ознаки нічим не перекрити.
    Порожнє значення без точного рядка закриває лише рядки, де не збіглось жодне конкретне.
    """
    ledger = Ledger(catalog)
    n = len(ledger.texts)
    if n == 0:
        return ledger

    concrete = [(pattern, value) for pattern, value in rules if value != EMPTY_VALUE]
    empty = [pattern for pattern, value in rules if value == EMPTY_VALUE]
    literals = pl.Series([literal_pattern(text) for text in ledger.texts.to_list()])

    exact_masks: dict[str, pl.Series] = {}
    general_masks: dict[str, pl.Series] = {}
    for pattern, value in concrete:
        hit = match_mask(ledger.texts, pattern)
        exact_hit = hit & (literals == pattern)
        general_hit = hit & ~exact_hit
        exact_masks[value] = exact_hit if value not in exact_masks else exact_masks[value] | exact_hit
        general_masks[value] = (
            general_hit if value not in general_masks else general_masks[value] | general_hit
        )

    exact_count, exact_value = _unique_choice(exact_masks, n)
    general_count, general_value = _unique_choice(general_masks, n)
    exact_empty = pl.Series("exact_empty", [False] * n, dtype=pl.Boolean)
    for pattern in empty:
        hit = match_mask(ledger.texts, pattern)
        exact_empty = exact_empty | (hit & (literals == pattern))
    choice = pl.DataFrame(
        {
            "exact_count": exact_count,
            "exact_value": exact_value,
            "general_count": general_count,
            "general_value": general_value,
            "exact_empty": exact_empty,
        }
    )
    chosen = choice.select(
        pl.when(pl.col("exact_count") == 1)
        .then(pl.col("exact_value"))
        .when(pl.col("exact_count") > 1)
        .then(pl.lit(None, dtype=pl.String))
        .when(pl.col("exact_empty"))
        .then(pl.lit(EMPTY_VALUE))
        .when(pl.col("general_count") == 1)
        .then(pl.col("general_value"))
        .otherwise(pl.lit(None, dtype=pl.String))
        .alias("value")
    ).to_series()
    ledger.settle_values(chosen)

    if empty:
        empty_hit = pl.Series([False] * n)
        for pattern in empty:
            empty_hit = empty_hit | match_mask(ledger.texts, pattern)
        no_concrete = (exact_count == 0) & (general_count == 0)
        blanks = pl.select(
            pl.when(empty_hit & no_concrete).then(pl.lit(EMPTY_VALUE)).otherwise(None).alias("value")
        ).to_series()
        ledger.settle_values(blanks, weak=True)
    return ledger


def _unique_choice(masks: dict[str, pl.Series], n: int) -> tuple[pl.Series, pl.Series]:
    """Скільки різних значень збіглось на кожному рядку, і яке саме — якщо рівно одне."""
    if not masks:
        return (
            pl.Series("count", [0] * n, dtype=pl.UInt32),
            pl.Series("value", [None] * n, dtype=pl.String),
        )
    frame = pl.DataFrame({name: hit.cast(pl.UInt32) for name, hit in masks.items()})
    count = frame.sum_horizontal().cast(pl.UInt32)
    expr = pl.lit(None, dtype=pl.String)
    for name in frame.columns:
        expr = pl.when(pl.col(name) > 0).then(pl.lit(name)).otherwise(expr)
    value = frame.select(expr.alias("value")).to_series()
    return count, value


def _replay_keeping(catalog: Catalog, rules: list[tuple[str, str]], given_up: pl.Series | None) -> Ledger:
    ledger = replay(catalog, rules)
    if given_up is not None:
        ledger.given_up = given_up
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
            "Запустіть filter або приберіть колонку, щоб розбирались усі рядки."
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
    given_up: pl.Series | None = None
    system = extract_system(config, spec)
    start_calls = llm.usage.calls

    while True:
        ledger = _replay_keeping(catalog, patterns.rules(spec.name), given_up)
        idx = ledger.pick(options.pick)
        if idx is None or llm.usage.calls - start_calls >= options.max_calls:
            break
        text = ledger.texts[idx]
        before = ledger.settled
        known = (
            [v for v in patterns.data.get(spec.name, {}) if v != EMPTY_VALUE] if not spec.is_closed else []
        )
        null_gate = [False]
        evidence = _evidence_tokens(config, spec)
        asked: Asked[tuple[str, str]] = ask(
            llm,
            system=system,
            text=text,
            similar=ledger.similar(idx, options.examples),
            schema=ExtractAnswer,
            validate=lambda a, t=text, s=spec, current=ledger, gate=null_gate, tokens=evidence: _validate(
                a, t, s, current, gate, tokens
            ),
            retries=options.retries,
            known_values=known,
        )
        rule, kind, note = asked.answer, "value", ""
        if rule is None:
            # Значення без ознаки з опису ринку не зберігаємо: це здогад.
            rule = None if _discard_guess(asked.error) else _fallback(asked.partial, text, spec)
            if rule:
                kind, note = "fallback", f"патерн відхилено ({asked.error}); збережено точний збіг"
            else:
                # Патерн не знайдено: точний збіг повного рядка з порожнім значенням
                rule = (literal_pattern(text), EMPTY_VALUE)
                kind, note = "fallback", f"патерн не знайдено ({asked.error}); точний збіг, значення порожнє"

        pattern, value = rule
        patterns.add(spec.name, value, pattern)
        ledger = _replay_keeping(catalog, patterns.rules(spec.name), given_up)
        # Загальний патерн не дав однозначного значення цьому рядку (0 або 2+ збіги):
        # фіксуємо рішення лише на повному рядку, решта неоднозначних лишається в черзі.
        exact = literal_pattern(text)
        if value != EMPTY_VALUE and exact != pattern and not bool(ledger.settled[idx]):
            patterns.add(spec.name, value, exact)
            note = note or "немає однозначного збігу; збережено точний рядок"
            ledger = _replay_keeping(catalog, patterns.rules(spec.name), given_up)
        if not bool(ledger.settled[idx]):
            ledger.give_up(idx)
        given_up = ledger.given_up
        _emit(on_step, llm, ledger, spec, kind, pattern, value, _fresh(before, ledger), note)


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


def _fresh(before: pl.Series, ledger: Ledger) -> tuple[int, int]:
    fresh = ledger.settled & ~before
    return int(fresh.sum()), int(ledger.counts.filter(fresh).sum() or 0)


def _validate(
    answer: ExtractAnswer,
    text: str,
    spec: FieldSpec,
    ledger: Ledger,
    null_gate: list[bool],
    evidence: set[str],
) -> tuple[str, str]:
    value = normalize_value(answer.value, spec)
    if value == EMPTY_VALUE:
        if spec.is_closed and not null_gate[0]:
            null_gate[0] = True
            raise ResponseError(_NULL_RECHECK)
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
    if spec.is_closed:
        matched = _matched_text(text, pattern)
        if matched and not _evidence_supported(matched, evidence):
            raise ResponseError(_UNKNOWN_EVIDENCE)
    if not spec.is_closed and has_digits(value):
        mixed = mixed_numbers(ledger.texts, pattern)
        if mixed:
            shown = ", ".join(f"«{m}»" for m in mixed)
            raise ResponseError(
                f"pattern збігається з фрагментами з різними числами ({shown}), тож конкретне "
                f"значення {value!r} не підійде всім. Зафіксуй у pattern конкретне число для цього значення."
            )
    return pattern, value


def _discard_guess(error: str | None) -> bool:
    return bool(error) and error.startswith(_UNKNOWN_EVIDENCE)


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
