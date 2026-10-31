"""`filter`: відсіює рядки, що не описують об'єкт дослідження."""

from __future__ import annotations

from dataclasses import dataclass

import polars as pl

from adn.config import INCLUDE_COLUMN, MarketConfig
from adn.engine import (
    Asked,
    Catalog,
    Ledger,
    LoopOptions,
    StepCallback,
    StepEvent,
    ask,
    build_catalog,
    fragments,
)
from adn.llm import LLMClient
from adn.prompts import filter_system
from adn.rules import (
    BULKY_PATTERN_MESSAGE,
    PatternError,
    PatternList,
    RowMarks,
    check_pattern,
    clean_pattern,
    is_bulky_pattern,
    is_literal_pattern,
    literal_pattern,
    match_mask,
    row_keys,
)
from adn.schemas import FilterAnswer, RecheckRequest, ResponseError

INCLUDE = "include"
EXCLUDE = "exclude"
TASK = "include/exclude"


@dataclass(frozen=True)
class FilterStats:
    rows: int
    included: int
    excluded: int
    blank: int
    undecided: int
    uniques: int
    include_patterns: int
    exclude_patterns: int
    exact_rows: int = 0  # рішень для окремих довгих рядків (rows.yml)
    stale: int = 0  # збережених точних збігів, що не знаходять жодного рядка
    outside: int = 0  # рядків із кодом товару поза `codes` (вирішено без LLM)


@dataclass(frozen=True)
class FilterResult:
    frame: pl.DataFrame  # той самий файл + колонка include (true/false, null — не вирішено)
    stats: FilterStats


def replay(
    catalog: Catalog, include: PatternList, exclude: PatternList, marks: RowMarks | None = None
) -> Ledger:
    """Рішення — чиста функція від файлів патернів і rows.yml. Exclude сильніший за include,
    рішення для окремого рядка (rows.yml) — за обидва."""
    ledger = Ledger(catalog)
    for pattern in exclude.items:
        ledger.settle(match_mask(ledger.texts, pattern), EXCLUDE, overwrite=True)
    for pattern in include.items:
        ledger.settle(match_mask(ledger.texts, pattern), INCLUDE)
    if marks is not None:
        # Рішення для окремого рядка конкретніше за будь-який патерн.
        keys = row_keys(ledger.texts)
        for decision in (EXCLUDE, INCLUDE):
            ledger.settle(keys.is_in(list(marks.filter_keys(decision))), decision, overwrite=True)
    return ledger


def stale_exact(catalog: Catalog, include: PatternList, exclude: PatternList, marks: RowMarks) -> int:
    """Точні збіги (`^…$` і хеші), що не знаходять жодного рядка: змінилась нормалізація тексту."""
    texts = catalog.texts
    stale = sum(
        1
        for pattern in (*include.items, *exclude.items)
        if is_literal_pattern(pattern) and not match_mask(texts, pattern).any()
    )
    present = set(row_keys(texts).to_list())
    for decision in (INCLUDE, EXCLUDE):
        stale += len(marks.filter_keys(decision) - present)
    return stale


def filter_rows(
    frame: pl.DataFrame,
    column: str,
    config: MarketConfig,
    llm: LLMClient,
    include: PatternList,
    exclude: PatternList,
    options: LoopOptions,
    on_step: StepCallback | None = None,
    marks: RowMarks | None = None,
    outside: pl.Series | None = None,
) -> FilterResult:
    """`outside` — рядки поза ринком без LLM (код товару не з `codes` конфігу)."""
    marks = marks if marks is not None else RowMarks(None)
    source = frame
    if outside is not None:
        source = frame.with_columns(pl.when(outside).then(None).otherwise(pl.col(column)).alias(column))
    catalog = build_catalog(source, column, catalog_key=options.catalog_key)
    stale = stale_exact(catalog, include, exclude, marks)
    ledger = replay(catalog, include, exclude, marks)
    system = filter_system(config)
    start_calls = llm.usage.calls
    reask: set[str] = set()  # включені рядки, які зачепив підтверджений exclude: перепитуємо окремо

    while (idx := ledger.pick(options.pick)) is not None:
        if llm.usage.calls - start_calls >= options.max_calls:
            break
        text = ledger.texts[idx]
        shown: set[str] = set()  # патерни, конфлікти яких модель уже бачила
        asked: Asked[FilterAnswer] = ask(
            llm,
            system=system,
            text=text,
            similar=ledger.similar(
                idx, options.examples, prompt_chars=options.prompt_chars, clip_mode=options.clip_mode
            ),
            schema=FilterAnswer,
            validate=lambda a, t=text, seen=shown: _validate(a, t, ledger, seen),
            retries=options.retries,
            prompt_chars=options.prompt_chars,
            clip_mode=options.clip_mode,
        )
        answer, kind, note = asked.answer, "", ""
        partial = asked.partial
        if answer is None and isinstance(partial, FilterAnswer):
            # Рішення модель дала, а патерн непридатний: фіксуємо лише цей точний опис.
            exact = literal_pattern(text)
            answer = FilterAnswer(
                include_pattern=exact if partial.include else None,
                exclude_pattern=None if partial.include else exact,
            )
            verdict = INCLUDE if partial.include else EXCLUDE
            kind = "fallback"
            note = f"{verdict}: патерн відхилено ({asked.error}); збережено точний збіг"
        if answer is None:
            ledger.give_up(idx)
            _emit(on_step, llm, ledger, "failed", "", None, (0, 0), note=asked.error or "")
            continue

        store, decision = (include, INCLUDE) if answer.include else (exclude, EXCLUDE)
        cleaned = clean_pattern(answer.pattern)
        if kind == "fallback" and is_bulky_pattern(cleaned):
            # Копію довгої декларації не пишемо як regex: рішення — лише для цього рядка.
            marks.add_filter(decision, text)
            hit = ledger.texts == text
            cleaned = f"rows.yml#{decision}"
        else:
            store.add(cleaned)
            hit = match_mask(ledger.texts, cleaned)
        if answer.include:
            newly = ledger.settle(hit, decision)
        else:
            # Включені рядки, які exclude перевернув би, не перевертаємо мовчки: модель оцінить
            # кожен окремо, а рішення для рядка (rows.yml) сильніше за патерн.
            marked = row_keys(ledger.texts).is_in(list(marks.filter_keys(INCLUDE)))
            back = (hit & ledger.settled & (ledger.values == INCLUDE) & ~marked).fill_null(False)
            newly = ledger.settle(hit & ~marked, decision, overwrite=True)
            if back.any():
                ledger.reopen(back)
                reask.update(ledger.texts.filter(back).to_list())
                note = f"повернуто на перегляд включених рядків: {int(back.sum())}"
        _mark_reasked(ledger, reask, marks)
        shown_value = None if kind == "fallback" else decision
        _emit(on_step, llm, ledger, kind or decision, cleaned, shown_value, newly, note=note)

    # Фінальні рішення — з файлів патернів (повторюваний результат без LLM).
    final = replay(catalog, include, exclude, marks)
    return _finish(frame, catalog, final, include, exclude, marks, stale, outside)


def _mark_reasked(ledger: Ledger, reask: set[str], marks: RowMarks) -> None:
    """Повернутий на перегляд рядок, який знову вирішено, отримує рішення для рядка."""
    if not reask:
        return
    done = (ledger.settled & ledger.texts.is_in(list(reask))).fill_null(False)
    for text, value in zip(ledger.texts.filter(done), ledger.values.filter(done), strict=True):
        marks.add_filter(value, text)
        reask.discard(text)


def _validate(
    answer: FilterAnswer, text: str, ledger: Ledger, shown: set[str] | None = None
) -> FilterAnswer:
    """Структура відповіді: коректний патерн, що збігається з ROW. Суперечність із уже вирішеними
    рядками моделі показується: той самий патерн після показу — її рішення (`shown`), новий —
    перевіряється знову."""
    try:
        check_pattern(answer.pattern)
    except PatternError as exc:
        raise ResponseError(str(exc)) from exc
    if not match_mask(pl.Series([text]), answer.pattern)[0]:
        raise ResponseError("патерн не збігається з наданим рядком (ROW)")
    if is_bulky_pattern(answer.pattern):
        raise ResponseError(BULKY_PATTERN_MESSAGE)
    hit = match_mask(ledger.texts, answer.pattern)
    decision = INCLUDE if answer.include else EXCLUDE
    verdict = pl.select(pl.when(hit).then(pl.lit(decision)).otherwise(None)).to_series()
    clash = ledger.clashes(verdict, answer.pattern, limit=SWEEP_SHOWN)
    if shown is None or answer.pattern in shown:
        return answer
    words = f" Слова, які патерн зачіпає в усьому файлі (рядків): {_words(ledger, hit, answer.pattern)}."
    if not clash:
        swept = _swept(ledger, text, hit, answer.pattern) if not answer.include else []
        if not swept:
            return answer
        # Exclude сильніший за include: рядок ринку, який він заодно виключить, уже ніщо не поверне.
        shown.add(answer.pattern)
        rows = "; ".join(f"«{row}»" for row in swept)
        raise RecheckRequest(
            f"exclude_pattern також виключить ще не розглянуті рядки (фрагменти навколо збігу): {rows}. "
            "Exclude сильніший, тож товар ринку серед них уже ніщо не поверне. Якщо всі вони поза ринком "
            "— поверни той самий патерн; інакше звуж його до ознаки, що робить товар ROW поза ринком." + words
        )
    shown.add(answer.pattern)
    rows = "; ".join(f"«{row}»" for row, _, _ in clash)
    if answer.include:
        raise RecheckRequest(
            f"include_pattern також збігається з рядками, які вже ВИКЛЮЧЕНО: {rows}. Вони лишаться "
            "виключеними (exclude сильніший), але патерн вирішить і ще не розглянуті рядки. Якщо він "
            "описує вид товару ринку — поверни той самий патерн; якщо ловить лише бренд чи спільне "
            "слово — звуж його." + words
        )
    raise RecheckRequest(
        f"exclude_pattern також збігається з рядками, які вже позначено як ОБ'ЄКТ ДОСЛІДЖЕННЯ: {rows}. "
        "Exclude сильніший, тож вони стануть поза ринком. Якщо це справді товари поза ринком (раніше "
        "рішення було хибним) — поверни той самий патерн; інакше звуж його до ознаки товару цього рядка."
        + words
    )


SWEEP_SHOWN = 5  # скільки ще не розглянутих рядків exclude показати моделі
SWEEP_WORDS = 10  # скільки різних слів збігу перелічити


def _words(ledger: Ledger, hit: pl.Series, pattern: str) -> str:
    """Різні слова, які зачепив патерн, з кількістю рядків: видно, що він ловить ще й чуже слово."""
    word = rf"(?i)\w*(?:{clean_pattern(pattern)})\w*"
    counts = (
        pl.DataFrame({"text": ledger.texts, "n": ledger.counts})
        .filter(hit.fill_null(False))
        .select(pl.col("text").str.extract(word, 0).str.to_lowercase().alias("word"), "n")
        .group_by("word")
        .agg(pl.col("n").sum())
        .sort("n", "word", descending=[True, False])
        .head(SWEEP_WORDS)
    )
    return ", ".join(f"{w} ({n})" for w, n in counts.iter_rows())


def _swept(ledger: Ledger, text: str, hit: pl.Series, pattern: str) -> list[str]:
    """Ще не розглянуті рядки, які exclude заодно вирішить: по одному на кожне слово, яке зачепив
    патерн (найчастіші першими), фрагментом довкола збігу — щоб модель бачила всі його прочитання."""
    others = (hit & ~ledger.settled & (ledger.texts != text)).fill_null(False)
    if not others.any():
        return []
    word = rf"(?i)\w*(?:{clean_pattern(pattern)})\w*"
    rows = (
        pl.DataFrame({"text": ledger.texts, "n": ledger.counts})
        .filter(others)
        .with_columns(pl.col("text").str.extract(word, 0).str.to_lowercase().alias("word"))
        .sort("n", descending=True)
        .unique("word", keep="first", maintain_order=True)
        .head(SWEEP_SHOWN)
    )
    return fragments(rows["text"], pattern)


def _emit(
    on_step: StepCallback | None,
    llm: LLMClient,
    ledger: Ledger,
    kind: str,
    pattern: str,
    value: str | None,
    newly: tuple[int, int],
    *,
    note: str,
) -> None:
    if on_step is None:
        return
    on_step(
        StepEvent(
            task=TASK,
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


def _finish(
    frame: pl.DataFrame,
    catalog: Catalog,
    ledger: Ledger,
    include: PatternList,
    exclude: PatternList,
    marks: RowMarks,
    stale: int,
    outside: pl.Series | None = None,
) -> FilterResult:
    decisions = pl.DataFrame({"key": ledger.texts, "decision": ledger.values})
    joined = catalog.keys.to_frame().join(decisions, on="key", how="left", maintain_order="left")
    flag = (
        pl.when(pl.col("key") == "")
        .then(pl.lit(False))  # порожній опис не описує об'єкт дослідження
        .when(pl.col("decision") == INCLUDE)
        .then(pl.lit(True))
        .when(pl.col("decision") == EXCLUDE)
        .then(pl.lit(False))
        .otherwise(None)
        .alias(INCLUDE_COLUMN)
    )
    column = joined.select(flag).to_series()
    out = frame.drop(INCLUDE_COLUMN, strict=False).with_columns(column)

    skipped = int(outside.sum()) if outside is not None else 0
    blank = int((catalog.keys == "").sum()) - skipped
    included = int(column.sum() or 0)
    undecided = int(column.is_null().sum())
    return FilterResult(
        frame=out,
        stats=FilterStats(
            rows=frame.height,
            included=included,
            excluded=frame.height - included - undecided,
            blank=blank,
            undecided=undecided,
            uniques=len(catalog.texts),
            include_patterns=len(include.items),
            exclude_patterns=len(exclude.items),
            exact_rows=sum(len(marks.filter_keys(d)) for d in (INCLUDE, EXCLUDE)),
            stale=stale,
            outside=skipped,
        ),
    )
