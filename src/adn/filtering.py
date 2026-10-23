"""`filter`: відсіює рядки, що не описують об'єкт дослідження."""

from __future__ import annotations

from dataclasses import dataclass

import polars as pl
from rapidfuzz import fuzz, process, utils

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
    clip,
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


@dataclass(frozen=True)
class FilterResult:
    frame: pl.DataFrame  # той самий файл + колонка include (true/false, null — не вирішено)
    stats: FilterStats


def replay(
    catalog: Catalog, include: PatternList, exclude: PatternList, marks: RowMarks | None = None
) -> Ledger:
    """Рішення — чиста функція від файлів патернів і rows.yml. Exclude сильніший за include."""
    ledger = Ledger(catalog)
    keys = row_keys(ledger.texts) if marks is not None else None
    for pattern in exclude.items:
        ledger.settle(match_mask(ledger.texts, pattern), EXCLUDE, overwrite=True)
    if keys is not None and marks is not None:
        ledger.settle(keys.is_in(list(marks.filter_keys(EXCLUDE))), EXCLUDE, overwrite=True)
    for pattern in include.items:
        ledger.settle(match_mask(ledger.texts, pattern), INCLUDE)
    if keys is not None and marks is not None:
        ledger.settle(keys.is_in(list(marks.filter_keys(INCLUDE))), INCLUDE)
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
) -> FilterResult:
    marks = marks if marks is not None else RowMarks(None)
    catalog = build_catalog(frame, column, catalog_key=options.catalog_key)
    stale = stale_exact(catalog, include, exclude, marks)
    ledger = replay(catalog, include, exclude, marks)
    system = filter_system(config)
    start_calls = llm.usage.calls

    while (idx := ledger.pick(options.pick)) is not None:
        if llm.usage.calls - start_calls >= options.max_calls:
            break
        text = ledger.texts[idx]
        recheck = [False]
        asked: Asked[FilterAnswer] = ask(
            llm,
            system=system,
            text=text,
            similar=ledger.similar(
                idx, options.examples, prompt_chars=options.prompt_chars, clip_mode=options.clip_mode
            ),
            schema=FilterAnswer,
            validate=lambda a, t=text, gate=recheck: _validate(a, t, ledger, gate),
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
        newly = ledger.settle(hit, decision, overwrite=not answer.include)
        shown_value = None if kind == "fallback" else decision
        _emit(on_step, llm, ledger, kind or decision, cleaned, shown_value, newly, note=note)

    # Фінальні рішення — з файлів патернів (повторюваний результат без LLM).
    final = replay(catalog, include, exclude, marks)
    return _finish(frame, catalog, final, include, exclude, marks, stale)


def _validate(
    answer: FilterAnswer, text: str, ledger: Ledger, recheck: list[bool] | None = None
) -> FilterAnswer:
    """`recheck` — чи вже перепитано модель про цей рядок (раз на рядок): про include, що зачіпає
    виключені рядки, або про exclude, що заодно виключає схожі на ринок рядки."""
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
    clash = ledger.clashes(verdict)
    if not clash:
        if answer.include or recheck is None or recheck[0]:
            return answer
        swept = _market_like(ledger, text, hit)
        if not swept:
            return answer
        # Exclude сильніший за include: рядок ринку, який він заодно виключить, уже ніщо не поверне.
        recheck[0] = True
        shown = "; ".join(f"«{row}»" for row in swept)
        raise RecheckRequest(
            f"exclude_pattern також виключить ще не розглянуті рядки, схожі на вже підтверджені товари "
            f"ринку: {shown}. Exclude сильніший за include, тож товар ринку серед них уже ніщо не поверне. "
            "Якщо вони — такі самі товари поза ринком, як ROW, поверни той самий патерн. Інакше звузь "
            "його до слів, що називають сам товар цього рядка."
        )
    shown = "; ".join(f"«{row}»" for row, _, _ in clash)
    if answer.include:
        # Exclude сильніший за include, тож загальна ознака + вужчий exclude — це «А, але не Б», якого
        # regex без lookahead не пише. Але збіг із виключеними рядками буває й ознакою занадто широкого
        # include (бренд, спільне слово): рішення — за моделлю, рушій раз показує їй контрприклади.
        if recheck is None or recheck[0]:
            return answer
        recheck[0] = True
        raise RecheckRequest(
            f"include_pattern також збігається з рядками, які вже ВИКЛЮЧЕНО: {shown}. Вони лишаться "
            "виключеними (exclude сильніший), але патерн так само вирішить і ще не розглянуті рядки. "
            "Якщо він описує вид товару ринку, а ці рядки виключено з вужчої причини, — поверни той "
            "самий патерн. Якщо він ловить лише бренд, лінійку чи спільне слово — звуж його до ознаки "
            "товару ринку."
        )
    raise ResponseError(
        f"exclude_pattern збігається з рядками, які вже підтверджено як ОБ'ЄКТ ДОСЛІДЖЕННЯ: "
        f"{shown}. Те, що в них спільне з ROW (загальна шапка, категорія, матеріал), — не ознака: "
        "візьми слова, що називають сам товар цього рядка."
    )


SWEEP_POOL = 300  # скільки рядків, які exclude заодно вирішить, порівнювати з підтвердженими
INCLUDED_POOL = 1_000  # скільки підтверджених рядків ринку брати для порівняння
SWEEP_SHOWN = 3
# Рядок «схожий на ринок», коли схожість на найближчий підтверджений рядок ринку достатня і помітно
# вища, ніж на сам ROW. Без відриву спільна шапка декларацій робить «схожими» майже всі рядки.
MARKET_LIKE_MIN = 60
MARKET_LIKE_MARGIN = 15


def _market_like(ledger: Ledger, text: str, hit: pl.Series) -> list[str]:
    """Ще не розглянуті рядки, які exclude заодно виключить і які схожіші на підтверджені рядки
    ринку, ніж на сам ROW. Рішення з даних, не з конфігу: рушій лише показує моделі контрприклади."""
    others = (hit & ~ledger.settled & (ledger.texts != text)).fill_null(False)
    included = (ledger.settled & (ledger.values == INCLUDE)).fill_null(False)
    if not others.any() or not included.any():
        return []
    pool = ledger.texts.filter(included)
    if len(pool) > INCLUDED_POOL:
        pool = pool.gather_every(len(pool) // INCLUDED_POOL + 1)
    swept = ledger.texts.filter(others)
    if len(swept) > SWEEP_POOL:
        swept = swept.gather_every(len(swept) // SWEEP_POOL + 1)
    market = pool.to_list()
    found: list[tuple[float, str]] = []
    for row in swept.to_list():
        near = process.extractOne(row, market, scorer=fuzz.token_set_ratio, processor=utils.default_process)
        own = fuzz.token_set_ratio(row, text, processor=utils.default_process)
        if near is not None and near[1] >= MARKET_LIKE_MIN and near[1] - own >= MARKET_LIKE_MARGIN:
            found.append((near[1] - own, row))
    found.sort(key=lambda item: -item[0])
    return [clip(row, 150) for _, row in found[:SWEEP_SHOWN]]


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

    blank = int((catalog.keys == "").sum())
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
        ),
    )
