"""`parse`: витягує характеристики з поля опису (по одній, цикл до вичерпання рядків).

Рушій доставляє рядок моделі, перевіряє структуру відповіді й зберігає рішення. Що є значенням —
вирішує модель за брифом конфігу; рушій не знає ні ринку, ні мови, ні одиниць."""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import polars as pl

from adn.config import (
    ADN_GROUP_COLUMN,
    ADN_KEY_COLUMN,
    INCLUDE_COLUMN,
    RESERVED_COLUMNS,
    FieldSpec,
    MarketConfig,
)
from adn.engine import (
    Asked,
    Catalog,
    ClipMode,
    Ledger,
    LoopOptions,
    StepCallback,
    StepEvent,
    ask,
    build_catalog,
    clip,
    fragments,
)
from adn.llm import LLMClient
from adn.prompts import extract_system
from adn.rules import (
    EMPTY_VALUE,
    VALUE_SLOT,
    PatternError,
    PendingStore,
    RowMarks,
    ValuePatterns,
    canonical_number,
    capture_groups,
    check_pattern,
    clean_pattern,
    extract_values,
    fold_confusables,
    fold_twins,
    full_pattern,
    is_bulky_pattern,
    is_literal_pattern,
    is_template,
    literal_pattern,
    match_mask,
    row_keys,
    scaled_template,
    widen_number_groups,
)
from adn.schemas import ExtractAnswer, RecheckRequest, ResponseError
from adn.tables import LookupCells

if TYPE_CHECKING:  # research і derive імпортують хелпери з parsing; зв'язок — лише в parse_fields
    from adn.derive import DerivedStore
    from adn.research import ResearchReport, ResearchStore

MAX_FIELD_WORKERS = 4  # поля розбираються паралельно: у кожного свій ledger і свій ліміт викликів


@dataclass(frozen=True)
class FieldStats:
    name: str
    filled: int  # рядків із значенням
    empty: int  # рядків, де значення немає за визначенням (value = null)
    undecided: int  # рядків, до яких не дійшов цикл (ліміт викликів / збій)
    patterns: int
    uniques: int
    stale: int = 0  # збережених точних збігів, що не знаходять жодного рядка
    dropped: tuple[str, ...] = ()  # збережені значення, яких більше немає в переліку конфігу
    waiting: int = 0  # рядків, чия пропозиція моделі чекає review (не входять в undecided)


@dataclass(frozen=True)
class ParseResult:
    frame: pl.DataFrame  # той самий файл + колонка на кожну характеристику + ADN_KEY_COLUMN
    scope_rows: int  # рядків, що розбирались (include = true або без колонки include)
    stats: list[FieldStats]
    research_cells: list[LookupCells] = field(default_factory=list)
    research: ResearchReport | None = None
    unfilled: int = 0  # рядків у розборі, де лишилась порожня характеристика (не похідна)


_NULL_RECHECK = (
    "value null: подумай ще раз. Якщо сам товар у рядку має ознаку дозволеного значення — за описом "
    "ринку чи за твоїм знанням ринку, — поверни його. Не вгадуй. Якщо ознаки немає — знову поверни null."
)
_WHY_NULL_RECHECK = "модель відповіла «немає» — попрошено перевірити ще раз"
_BULKY_PATTERN = (
    "pattern копіює рядок або довший за 80 символів. Залиш лише сталу коротку ознаку цього значення."
)
_WHY_BULKY = "шаблон копіює рядок замість короткої ознаки"
_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
_ANY_DIGIT = re.compile(r"\\d|\[[^]]*0-9")  # патерн бере будь-яку цифру: `\d` чи клас `[0-9]`
_MEASURE_BAD_NUMBER = (
    "value для measure має містити рівно одне число. Кілька чисел або жодного — поверни null."
)
_WHY_BAD_NUMBER = "значення — не одне число"
_MEASURE_ONE_GROUP = (
    "pattern для measure має рівно ОДНУ групу (…) навколо числа; решта дужок — (?:…). "
    "Число з групи (× scale) стане значенням кожного рядка, де збігся pattern."
)
_WHY_ONE_GROUP = "шаблон не виділяє рівно одне число групою (…)"
_WHY_CLASH = "шаблон змінив би вже вирішені рядки"


def replay(
    catalog: Catalog,
    rules: list[tuple[str, str]],
    exact_rows: dict[str, set[str]] | None = None,
    no_evidence: pl.Series | None = None,
) -> Ledger:
    """Значення — чиста функція від patterns.yml і rows.yml, порядок патернів нічого не вирішує.

    Рядок отримує значення лише коли збігається рівно одне. Немає збігу або кілька різних
    значень — рядок лишається невирішеним, його знову питають у LLM. Точне рішення для повного
    рядка (`^…$` чи хеш у rows.yml) сильніше за загальний патерн, точне «значення немає» — теж.
    Порожнє значення без точного рядка закриває лише рядки, де не збіглось жодне конкретне.
    `no_evidence` — рядки, де значення бути не може за будовою (вимір без жодної цифри): слабке
    «значення немає» без виклику LLM; будь-яке конкретне правило його перекриває.
    """
    ledger = Ledger(catalog)
    n = len(ledger.texts)
    if n == 0:
        return ledger

    concrete = [(pattern, value) for pattern, value in rules if value != EMPTY_VALUE]
    empty = [pattern for pattern, value in rules if value == EMPTY_VALUE]
    literals = pl.Series([literal_pattern(text) for text in ledger.texts.to_list()])
    keys = row_keys(ledger.texts) if exact_rows else None

    exact_values: list[pl.Series] = []
    general_values: list[pl.Series] = []
    for pattern, value in concrete:
        values = extract_values(ledger.texts, pattern, value)
        exact = literals == pattern
        exact_values.append(pl.select(pl.when(exact).then(values)).to_series())
        general_values.append(pl.select(pl.when(~exact).then(values)).to_series())
    if keys is not None and exact_rows:
        for value, hashes in exact_rows.items():
            if value == EMPTY_VALUE or not hashes:
                continue
            hit = keys.is_in(list(hashes))
            exact_values.append(pl.select(pl.when(hit).then(pl.lit(value))).to_series())

    exact_count, exact_value = _unique_choice(exact_values, n)
    general_count, general_value = _unique_choice(general_values, n)
    exact_empty = pl.Series("exact_empty", [False] * n, dtype=pl.Boolean)
    for pattern in empty:
        hit = match_mask(ledger.texts, pattern)
        exact_empty = exact_empty | (hit & (literals == pattern))
    if keys is not None and exact_rows and exact_rows.get(EMPTY_VALUE):
        exact_empty = exact_empty | keys.is_in(list(exact_rows[EMPTY_VALUE]))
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
    if no_evidence is not None and no_evidence.any():
        absent = pl.select(
            pl.when(no_evidence).then(pl.lit(EMPTY_VALUE)).otherwise(None).alias("value")
        ).to_series()
        ledger.settle_values(absent, weak=True)
    return ledger


def _unique_choice(values: list[pl.Series], n: int) -> tuple[pl.Series, pl.Series]:
    """Скільки різних значень дали правила кожному рядку, і яке саме — якщо рівно одне."""
    if not values:
        return (
            pl.Series("count", [0] * n, dtype=pl.UInt32),
            pl.Series("value", [None] * n, dtype=pl.String),
        )
    frame = pl.DataFrame({f"r{i}": series.cast(pl.String) for i, series in enumerate(values)})
    distinct = frame.select(pl.concat_list(pl.all()).list.drop_nulls().list.unique().alias("v"))["v"]
    count = distinct.list.len().cast(pl.UInt32)
    value = pl.select(pl.when(count == 1).then(distinct.list.first())).to_series()
    return count, value


def _replay_keeping(
    catalog: Catalog,
    rules: list[tuple[str, str]],
    given_up: pl.Series | None,
    exact_rows: dict[str, set[str]] | None = None,
    no_evidence: pl.Series | None = None,
) -> Ledger:
    ledger = replay(catalog, rules, exact_rows, no_evidence)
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
    marks: RowMarks | None = None,
    pending: PendingStore | None = None,
    research: ResearchStore | None = None,
    derived: DerivedStore | None = None,
) -> ParseResult:
    """Звичайні поля — з опису (патерни), далі групове research невирішених, наприкінці похідні поля
    (`from`) — зі значень їхнього джерела, уже з урахуванням research."""
    from adn.derive import DerivedStore, derive_values
    from adn.research import ResearchStore, run_research

    marks = marks if marks is not None else RowMarks(None)
    pending = pending if pending is not None else PendingStore(None)
    store = research if research is not None else ResearchStore(None)
    derived = derived if derived is not None else DerivedStore(None)
    specs = _select_specs(config, only)
    _check_columns(specs, column)
    scope = include_scope(frame)
    catalog = build_catalog(frame, column, scope, catalog_key=options.catalog_key)
    base = [spec for spec in specs if not spec.is_derived]
    late = [spec for spec in specs if spec.is_derived]
    dropped = {spec.name: _drop_disallowed(spec, patterns, marks) for spec in base}
    for name, values in store.drop_invalid(base).items():  # те саме для значень research
        dropped[name] = tuple(dict.fromkeys([*dropped[name], *values]))
    for spec in base:
        if spec.is_measure:  # значення попередніх запусків — в один запис («3мм» → «3 мм»)
            patterns.rename_values(spec.name, lambda value, s=spec: measure_format(value, s))
            marks.rename_field_values(spec.name, lambda value, s=spec: measure_format(value, s))
    stale = {spec.name: _stale_exact(catalog, patterns, marks, spec.name) for spec in base}
    _run_parallel(
        base,
        lambda spec, stop, step: _run_field(
            catalog, config, spec, llm, patterns, options, step, marks, pending, stop
        ),
        on_step,
    )

    finals = {spec.name: _final(catalog, spec, patterns, marks) for spec in base}
    for spec in base:  # вирішене правилами — більше не пропозиція на review
        final = finals[spec.name]
        pending.drop(spec.name, row_keys(final.texts.filter(final.settled)).to_list())
    # Пропозиція моделі чекає review: цю характеристику рядка вирішує аналітик, не research.
    held = {name: set(entries) for name, entries in pending.data.items()}
    report = None
    # Research — лише на вимогу (виклики моделі, пошук платний). Уже складені групи й правки
    # аналітика з Catalog застосовуються й без неї — без жодного виклику моделі.
    if base and (options.research or store.groups):
        report = run_research(
            llm,
            config,
            catalog,
            finals,
            base,
            store,
            options.max_search,
            allow_llm=options.research,
            held=held,
        )

    texts = catalog.texts.to_list()
    out = frame.drop(ADN_KEY_COLUMN, ADN_GROUP_COLUMN, strict=False)
    stats: list[FieldStats] = []
    cells: list[LookupCells] = []
    resolved: dict[str, list[str | None]] = {}
    for spec in base:
        final = finals[spec.name]
        fallback = store.overrides(spec.name, texts, skip=held.get(spec.name, set()))
        out, researched = _attach(out, catalog, final, spec, fallback)
        resolved[spec.name] = _resolved(final, fallback)
        if researched.any():
            cells.append(LookupCells(_column_of(spec), spec.name, researched))
        waiting = _waiting(catalog, pending, spec.name)
        stats.append(
            _stats(spec, catalog, final, patterns, marks, stale[spec.name], dropped[spec.name], waiting)
        )

    by_name = {spec.name: spec for spec in config.field_specs()}
    for spec in late:
        origin = by_name[str(spec.source)]
        if origin.name not in resolved:  # --only без джерела: його значення — зі збережених правил
            fallback = store.overrides(origin.name, texts)
            resolved[origin.name] = _resolved(_final(catalog, origin, patterns, marks), fallback)
        sources = resolved[origin.name]
        if options.max_calls > 0:
            derive_values(llm, config, spec, origin, [v for v in sources if v], derived, options.max_calls)
        mapped = [derived.get(spec.name, value) if value else None for value in sources]
        out = _put_column(out, catalog, spec, pl.Series("v", [m or None for m in mapped], dtype=pl.String))
        stats.append(_derived_stats(spec, catalog, sources, mapped, derived))

    if report is not None:
        # Останніми — службові: ключ опису і його група research (рядок групи в аркуші Catalog).
        out = out.with_columns(
            _row_keys(catalog), _by_row(catalog, store.groups_of(texts), ADN_GROUP_COLUMN)
        )
    return ParseResult(
        frame=out,
        scope_rows=catalog.total_rows,
        stats=stats,
        research_cells=cells,
        research=report,
        unfilled=_unfilled(catalog, resolved, held),
    )


def _unfilled(
    catalog: Catalog, resolved: dict[str, list[str | None]], held: dict[str, set[str]]
) -> int:
    """Рядків файлу, де хоч одна характеристика порожня й не чекає review (є що досліджувати)."""
    keys = row_keys(catalog.texts).to_list()
    counts = catalog.counts.to_list()
    return sum(
        count
        for index, (key, count) in enumerate(zip(keys, counts, strict=True))
        if any(values[index] is None and key not in held.get(name, ()) for name, values in resolved.items())
    )


def _final(catalog: Catalog, spec: FieldSpec, patterns: ValuePatterns, marks: RowMarks) -> Ledger:
    return replay(catalog, patterns.rules(spec.name), marks.field_marks(spec.name), _no_digits(catalog, spec))


def _resolved(ledger: Ledger, fallback: pl.Series) -> list[str | None]:
    """Значення кожного унікального опису: рішення правил, інакше research; None — немає."""
    out: list[str | None] = []
    for settled, value, assumed in zip(
        ledger.settled.to_list(), ledger.values.to_list(), fallback.to_list(), strict=True
    ):
        out.append(value if settled and value and value != EMPTY_VALUE else assumed)
    return out


def _derived_stats(
    spec: FieldSpec,
    catalog: Catalog,
    sources: list[str | None],
    mapped: list[str | None],
    derived: DerivedStore,
) -> FieldStats:
    counts = catalog.counts.to_list()
    filled = sum(c for c, m in zip(counts, mapped, strict=True) if m)
    undecided = sum(c for c, s, m in zip(counts, sources, mapped, strict=True) if s and m is None)
    return FieldStats(
        name=spec.name,
        filled=filled,
        empty=sum(counts) - filled - undecided,
        undecided=undecided,
        patterns=derived.mapped(spec.name),
        uniques=len(sources),
    )


def _row_keys(catalog: Catalog) -> pl.Series:
    """Ключ рядка файлу (хеш опису) — службова колонка для звірок."""
    return _by_row(catalog, row_keys(catalog.texts), ADN_KEY_COLUMN)


def _by_row(catalog: Catalog, per_text: pl.Series, name: str) -> pl.Series:
    """Значення по унікальних описах → по рядках файлу (рядок поза розбором — null)."""
    mapping = dict(zip(catalog.texts.to_list(), per_text.to_list(), strict=True))
    return pl.Series(name, [mapping.get(text) for text in catalog.keys.to_list()], dtype=pl.String)


def _column_of(spec: FieldSpec) -> str:
    return measure_column(spec) if spec.is_measure else spec.name


def _run_parallel(specs: list[FieldSpec], run, on_step: StepCallback | None) -> None:
    """Поля — паралельно; Ctrl+C зупиняє всі після поточного виклику (усе знайдене вже збережено)."""
    stop = threading.Event()
    lock = threading.Lock()

    def step(event: StepEvent) -> None:
        if on_step is not None:
            with lock:
                on_step(event)

    pool = ThreadPoolExecutor(max_workers=max(1, min(MAX_FIELD_WORKERS, len(specs))))
    try:
        for future in as_completed([pool.submit(run, spec, stop, step) for spec in specs]):
            future.result()
    except BaseException:
        stop.set()
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def _no_digits(catalog: Catalog, spec: FieldSpec) -> pl.Series | None:
    """Вимір — число: рядок без жодної цифри його не має (структура, а не знання про ринок)."""
    return ~catalog.texts.str.contains(r"\d") if spec.is_measure else None


def _drop_disallowed(spec: FieldSpec, patterns: ValuePatterns, marks: RowMarks) -> tuple[str, ...]:
    """Перелік у конфігу змінився: збережені значення поза ним більше не застосовуємо
    (інакше вони потрапили б у таблицю). Їхні рядки знову йдуть у LLM."""
    if not spec.is_closed:
        return ()

    def allowed(value: str) -> bool:
        try:
            return normalize_value(value, spec) == value
        except ResponseError:
            return False

    dropped = patterns.drop_values(spec.name, allowed) + marks.drop_field_values(spec.name, allowed)
    return tuple(dict.fromkeys(dropped))


def _check_columns(specs: list[FieldSpec], column: str) -> None:
    """Колонка характеристики не може затерти опис чи службову колонку."""
    protected = {column.casefold(), *RESERVED_COLUMNS}
    clash = [s.name for s in specs if {s.name.casefold(), measure_column(s).casefold()} & protected]
    if clash:
        raise ValueError(
            f"Характеристика {', '.join(map(repr, clash))} збігається з колонкою опису "
            f"{column!r} або службовою колонкою — перейменуйте її в конфігу."
        )


def _stale_exact(catalog: Catalog, patterns: ValuePatterns, marks: RowMarks, field: str) -> int:
    """Точні збіги (`^…$` і хеші), що не знаходять жодного рядка: змінилась нормалізація тексту."""
    texts = catalog.texts
    stale = sum(
        1
        for pattern, _value in patterns.rules(field)
        if is_literal_pattern(pattern) and not match_mask(texts, pattern).any()
    )
    stored = set().union(*marks.field_marks(field).values())
    present = set(row_keys(texts).to_list()) if stored else set()
    return stale + len(stored - present)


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
    marks: RowMarks,
    pending: PendingStore | None = None,
    stop: threading.Event | None = None,
) -> None:
    # Рядок, чия пропозиція чекає review, вирішує аналітик: модель його не перепитує (та сама відповідь
    # щоразу — лише витрата). Правило, що з'явиться пізніше, все одно його вирішить; --fresh — перепитає.
    given_up = _waiting(catalog, pending, spec.name)
    system = extract_system(config, spec)
    absent = _no_digits(catalog, spec)
    used = 0
    while stop is None or not stop.is_set():
        ledger = _replay_keeping(
            catalog, patterns.rules(spec.name), given_up, marks.field_marks(spec.name), absent
        )
        idx = ledger.pick(options.pick)
        if idx is None or used >= options.max_calls:
            break
        text = ledger.texts[idx]
        before = ledger.settled
        known = patterns.known_values(spec.name) if not spec.is_closed else []
        gates = [False, False, False]  # [null перепитано, конфлікт показано, охоплення показано]
        asked: Asked[tuple[str, str, bool]] = ask(
            llm,
            system=system,
            text=text,
            similar=ledger.similar(
                idx, options.examples, prompt_chars=options.prompt_chars, clip_mode=options.clip_mode
            ),
            schema=ExtractAnswer,
            validate=lambda a, t=text, current=ledger, g=gates: _validate(a, t, spec, current, g),
            retries=options.retries,
            known_values=known,
            prompt_chars=options.prompt_chars,
            clip_mode=options.clip_mode,
        )
        used += asked.calls
        if asked.answer is None:
            # Зірвана відповідь — не «ознаки немає»: рядок лишається невирішеним до наступного запуску.
            ledger.give_up(idx)
            given_up = ledger.given_up
            queued = pending is not None and _queue_for_review(pending, asked, text, spec)
            note = _unresolved_note(asked, queued)
            _emit(on_step, llm, ledger, spec, "unresolved", "", None, (0, 0), note, text)
            continue
        note = _retry_note(asked)
        pattern, value = _keep(catalog, patterns, marks, spec.name, text, idx, asked.answer, given_up)
        kind = "null" if value == EMPTY_VALUE else "pattern"
        if value != EMPTY_VALUE and pattern != asked.answer[0]:
            kind = "exact"
            note = _join(note, "значення збережено лише для цього рядка")
        ledger = _replay_keeping(
            catalog, patterns.rules(spec.name), given_up, marks.field_marks(spec.name), absent
        )
        if not bool(ledger.settled[idx]):
            ledger.give_up(idx)
        given_up = ledger.given_up
        shown = _shown_value(text, pattern, value)
        visible = pattern if kind == "pattern" else ""
        _emit(on_step, llm, ledger, spec, kind, visible, shown, _fresh(before, ledger), note, text)


_NEXT_RUN = "рядок лишається без значення; наступний запуск спитає його знову"
_NEXT_REVIEW = "рядок лишається без значення; пропозицію моделі додано в pending.yml (команда review)"
PENDING_FILE = "pending.yml"


def _join(*notes: str) -> str:
    return "; ".join(note for note in notes if note)


def _proposal(answer: object) -> str:
    if not isinstance(answer, ExtractAnswer):
        return "відповідь"
    return f"{answer.pattern} → {answer.value or 'немає'}"


def _retry_note(asked: Asked[tuple[str, str]]) -> str:
    """Відповідь прийнято не з першої спроби: що було відхилено (модель виправилась сама)."""
    if not asked.rejected:
        return ""
    reasons = "; ".join(dict.fromkeys(reason for _answer, reason in asked.rejected))
    return f"з {len(asked.rejected) + 1}-ї спроби; до того відхилено: {reasons}"


def _unresolved_note(asked: Asked[tuple[str, str]], queued: bool = False) -> str:
    """Чому рядок лишився без значення: кожна відповідь моделі й причина відмови."""
    lines = [
        f"спроба {i}: {_proposal(answer)} — {reason}" for i, (answer, reason) in enumerate(asked.rejected, 1)
    ]
    return "\n".join([*lines, _NEXT_REVIEW if queued else _NEXT_RUN])


def _queue_for_review(
    pending: PendingStore, asked: Asked[tuple[str, str]], text: str, spec: FieldSpec
) -> bool:
    """Остання відповідь моделі зі значенням — у pending.yml на рішення аналітика."""
    answer = asked.partial
    if not isinstance(answer, ExtractAnswer):
        return False
    try:
        value = normalize_value(answer.value, spec)
    except ResponseError:
        return False
    if spec.is_measure:
        value = measure_format(value, spec)
    if value == EMPTY_VALUE:
        return False
    pending.propose(spec.name, text, value, answer.pattern or "", [reason for _a, reason in asked.rejected])
    return True


def _shown_value(text: str, pattern: str, value: str) -> str:
    """Для логу: шаблон «{} мм» — значенням цього рядка («3 мм (шаблон {} мм)»)."""
    if not is_template(value):
        return value
    concrete = extract_values(pl.Series([text]), pattern, value)[0]
    return f"{concrete} (шаблон {value})" if concrete else value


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
            raise ResponseError(
                f"value {part!r} відсутнє в дозволеному переліку: {allowed}",
                f"«{part}» немає в переліку значень",
            )
        chosen.add(canonical)
    return "; ".join(v for v in spec.values if v in chosen)


def _fresh(before: pl.Series, ledger: Ledger) -> tuple[int, int]:
    fresh = ledger.settled & ~before
    return int(fresh.sum()), int(ledger.counts.filter(fresh).sum() or 0)


def _validate(
    answer: ExtractAnswer, text: str, spec: FieldSpec, ledger: Ledger, gates: list[bool]
) -> tuple[str, str, bool]:
    """(патерн, значення для patterns.yml, лише для цього рядка). Перевіряється лише структура."""
    value = normalize_value(answer.value, spec)
    if spec.is_measure:
        value = measure_format(value, spec)
    if value == EMPTY_VALUE:
        if spec.is_closed and not gates[0]:
            gates[0] = True
            raise RecheckRequest(_NULL_RECHECK, _WHY_NULL_RECHECK)
        # «Немає значення» не узагальнюється: лише ідентичний (повний) рядок, патерн моделі ігнорується.
        return literal_pattern(text), value, True
    pattern = clean_pattern(answer.pattern)
    if spec.is_measure or (not spec.is_closed and capture_groups(pattern)):
        pattern = _widen_number(pattern)
    if is_bulky_pattern(pattern):
        raise ResponseError(_BULKY_PATTERN, _WHY_BULKY)
    try:
        check_pattern(pattern)
    except PatternError as exc:
        raise ResponseError(str(exc), f"некоректний regex ({exc})") from exc
    if not match_mask(pl.Series([text]), pattern)[0]:
        folded = fold_confusables(pattern, text)
        if folded is None:
            raise ResponseError(
                "pattern не збігається з наданим рядком (ROW)", "шаблон не знаходиться в самому рядку"
            )
        pattern = folded
    if spec.is_measure:
        stored = _measure_rule(pattern, value, text, answer.scale, spec)
    elif not spec.is_closed and capture_groups(pattern):
        stored = _slot_rule(pattern, value, text)
    elif not spec.is_closed and _NUMBER.search(value) and _ANY_DIGIT.search(pattern):
        # Патерн бере будь-які числа, а value стале зі своїми числами: іншим рядкам дісталися б
        # числа ROW. Структурна суперечність, не знання про ринок.
        raise ResponseError(
            "value містить числа, а pattern без груп збігається з будь-якими числами (\\d), тож кожен "
            "рядок отримав би числа ROW. Або виділи числа value групами (…) — тоді кожен рядок отримає "
            "свої, — або впиши ці числа в pattern буквально.",
            "стале значення з числами під патерн, що бере будь-які числа",
        )
    else:
        stored = value
    new_values = extract_values(ledger.texts, pattern, stored)
    clash = ledger.clashes(new_values, pattern)
    if clash:
        if gates[1]:
            # Модель бачила конфлікт і наполягла: рішення лише для цього рядка, вирішені не чіпаємо.
            return pattern, stored, True
        gates[1] = True
        shown = "; ".join(f"«{row}» уже {old or 'без значення'} (нове {new})" for row, old, new in clash)
        brief = "; ".join(f"{old or 'без значення'} → {new}" for _row, old, new in clash)
        raise RecheckRequest(
            f"pattern збігається й з уже вирішеними рядками з іншим значенням: {shown}. Якщо твоє "
            "значення для ROW правильне — звуж pattern, щоб він їх не зачіпав, або поверни ту саму "
            "відповідь (тоді вона діятиме лише для ROW).",
            f"{_WHY_CLASH} ({brief})",
        )
    if is_template(stored) and not gates[2]:
        # Шаблон бере значення з кожного рядка, а модель бачила лише ROW: перед збереженням
        # показуємо, що він дасть іншим ще не вирішеним рядкам файлу. Стале значення однакове
        # скрізь — його охоплення стережуть конфлікти й перевірка чисел вище.
        preview = _spread(ledger, new_values, pattern, text)
        if preview:
            gates[2] = True
            raise RecheckRequest(
                f"pattern застосується й до інших рядків файлу і дасть їм: {preview}. Перевір кожне: "
                "якщо для котрогось рядка значення хибне (це інша ознака, інше число, інший товар) — "
                "зміни pattern, щоб він давав правильне значення або не зачіпав такі рядки. Якщо все "
                "правильно — поверни ту саму відповідь.",
                _WHY_SPREAD,
            )
    return pattern, stored, False


_SPREAD_VALUES = 6  # скільки різних значень показати моделі
_WHY_SPREAD = "показано, що шаблон дасть іншим рядкам файлу"


def _spread(ledger: Ledger, new_values: pl.Series, pattern: str, text: str) -> str:
    """Що нове правило дасть іще не вирішеним рядкам (крім ROW): значення × рядків, з фрагментом."""
    reach = (new_values.is_not_null() & ~ledger.settled & (ledger.texts != text)).fill_null(False)
    if not reach.any():
        return ""
    hits = pl.DataFrame(
        {"i": reach.arg_true(), "value": new_values.filter(reach), "rows": ledger.counts.filter(reach)}
    )
    top = (
        hits.group_by("value")
        .agg(pl.col("i").first(), pl.col("rows").sum(), pl.len().alias("uniques"))
        .sort("rows", "value", descending=[True, False])
    )
    shown = top.head(_SPREAD_VALUES)
    examples = fragments(ledger.texts.gather(shown["i"]), pattern)
    parts = [
        f"«{value}» — {rows} рядк. (напр. «{example}»)"
        for value, rows, example in zip(shown["value"], shown["rows"], examples, strict=True)
    ]
    rest = top.height - shown.height
    if rest:
        parts.append(f"і ще {rest} інших значень")
    return "; ".join(parts)


_WHY_SLOTS = "групи шаблону не відповідають числам у значенні"


def _slot_rule(pattern: str, value: str, text: str) -> str:
    """Шаблон відкритого значення з числами рядка: група N → N-те число value, стає `{}`.

    Формат (роздільники, порядок, слова довкола) — з value моделі; рушій лише позначає, які числа
    беруться з кожного рядка. «1200x600» + `(\\d+)\\*(\\d+)` → «{}x{}»."""
    full = full_pattern(pattern)
    row = pl.Series([text])
    captured = [row.str.extract(full, n)[0] for n in range(1, capture_groups(pattern) + 1)]
    numbers = [canonical_number(raw) for raw in captured]
    if any(number is None for number in numbers):
        raise ResponseError(
            "кожна група (…) має захоплювати в ROW одне число (решта дужок — (?:…)). Якщо значення не "
            "складається з чисел рядка — прибери групи: тоді value стале для кожного збігу.",
            _WHY_SLOTS,
        )
    out, at = [], 0
    for number in numbers:
        found = next((m for m in _NUMBER.finditer(value, at) if canonical_number(m.group()) == number), None)
        if found is None:
            raise ResponseError(
                f"група (…) захоплює в ROW {number}, а в value після попередніх чисел його немає. Групи "
                "мають захоплювати числа value як вони написані в рядку, у тому ж порядку; якщо value "
                "переводить чи переставляє числа — прибери групи (тоді value стале для кожного збігу).",
                _WHY_SLOTS,
            )
        out += [value[at : found.start()], VALUE_SLOT]
        at = found.end()
    template = "".join([*out, value[at:]])
    if extract_values(row, pattern, template)[0] is None:
        raise ResponseError(
            "pattern знаходить у ROW кілька різних наборів чисел. Зроби його специфічним для запису "
            "саме цієї характеристики (одиниця, роздільники, сусідні слова).",
            "шаблон бере в рядку кілька різних наборів чисел",
        )
    return template


def _measure_rule(pattern: str, value: str, text: str, scale: float | None, spec: FieldSpec) -> str:
    """Шаблон значення для measure («{} мм», «{}*0.001 кг»): група патерна × scale має дати value в ROW."""
    number = _value_number(value)
    if number is None:
        raise ResponseError(_MEASURE_BAD_NUMBER, _WHY_BAD_NUMBER)
    unit = _MEASURE_VALUE.fullmatch(value)
    units = _hint_unit_spellings(spec)
    if units and unit is not None and unit.group(2) and _unit_key(unit.group(2)) not in units:
        shown = ", ".join(units.values())
        raise ResponseError(
            f"value має бути в одиниці з MEANING ({shown}); число з іншою одиницею переведи через scale.",
            f"значення не в одиниці конфігу ({shown})",
        )
    groups = capture_groups(pattern)
    if groups == 0 and "\\d" not in pattern:
        # Число записане в самому патерні («100\s*мм»): значення стале для кожного збігу.
        matched = pl.Series([text]).str.extract(full_pattern(pattern), 0)[0] or ""
        found = {canonical_number(raw.replace(",", ".")) for raw in _NUMBER.findall(matched)}
        if found == {canonical_number(number)} and not scale:
            return value
    if groups != 1:
        raise ResponseError(_MEASURE_ONE_GROUP, _WHY_ONE_GROUP)
    template = scaled_template(_measure_template(value), scale)
    got = extract_values(pl.Series([text]), pattern, template)[0]
    if got is None:
        raise ResponseError(
            "група (…) захоплює в ROW кілька різних чисел або не число. Зроби pattern специфічним для "
            "запису саме цієї характеристики (одиниця, роздільники, сусідні слова).",
            "шаблон бере в рядку кілька різних чисел або не число",
        )
    if canonical_number(_value_number(got)) != canonical_number(number):
        raise ResponseError(
            f"група (…) × scale дає в ROW {got}, а value — {value}. Група має охоплювати саме число цієї "
            "характеристики; якщо рядок пише іншу одиницю — scale має переводити її в одиницю value.",
            f"шаблон дає в рядку {got}, а модель назвала {value}",
        )
    return template


def _measure_template(value: str) -> str:
    """«50 мм» → «{} мм»: число підставляється з групи патерна для кожного рядка."""
    match = _NUMBER.search(value)
    assert match is not None  # перевірено в _measure_rule
    return value[: match.start()] + VALUE_SLOT + value[match.end() :]


_MEASURE_VALUE = re.compile(r"\s*(\{\}(?:\*[\d.]+)?|\d+(?:[.,]\d+)?)\s*(.*?)\s*")


def measure_format(value: str, spec: FieldSpec) -> str:
    """Один запис виміру: «3мм», «3,00 MM» → «3 мм» (число канонічне, одиниця — як у прикладі hint).

    Без цього «3мм» і «3 мм» — різні значення: таблиця розходиться, а патерни конфліктують."""
    match = _MEASURE_VALUE.fullmatch(value)
    if value == EMPTY_VALUE or match is None:
        return value
    number, unit = match.groups()
    if not number.startswith(VALUE_SLOT):
        number = canonical_number(number) or number
    spellings = _hint_unit_spellings(spec)
    if unit:
        unit = spellings.get(_unit_key(unit), unit)
    elif len(spellings) == 1:
        unit = next(iter(spellings.values()))
    return f"{number} {unit}" if unit else number


def measure_column(spec: FieldSpec) -> str:
    """Назва колонки виміру в таблиці: значення там — лише число, одиниця — в назві.

    Одиниця (з прикладу в hint) дописується суфіксом: «товщина (мм)». Коли назва поля сама є
    одиницею («кг», «м²») чи без неї — колонка зветься як поле."""
    units = _hint_unit_spellings(spec)
    if not spec.is_measure or len(units) != 1:
        return spec.name
    key, unit = next(iter(units.items()))
    if key in _unit_key(spec.name):
        return spec.name
    return f"{spec.name} ({unit})"


def measure_checked(value: str, spec: FieldSpec) -> str:
    """Вимір без патерна (research): рівно одне число в одиниці конфігу, як і в parse.

    Діапазон («10–12»), наближення («≈12») чи інша одиниця — ResponseError: таке значення не
    лягає в числову колонку однозначно."""
    value = measure_format(value, spec)
    if value == EMPTY_VALUE:
        return value
    match = _MEASURE_VALUE.fullmatch(value)
    if _value_number(value) is None or measure_number(value) is None or match is None:
        raise ResponseError(_MEASURE_BAD_NUMBER, _WHY_BAD_NUMBER)
    units = _hint_unit_spellings(spec)
    if units and match.group(2) and _unit_key(match.group(2)) not in units:
        raise ResponseError(
            "value не в одиниці конфігу", f"значення не в одиниці конфігу ({', '.join(units.values())})"
        )
    return value


def checked_value(raw: str | None, spec: FieldSpec) -> str:
    """Значення без патерна (research, похідне поле): перелік — канонічний, вимір — одне число."""
    value = normalize_value(raw, spec)
    return measure_checked(value, spec) if spec.is_measure else value


def measure_unit(spec: FieldSpec) -> str:
    """Одиниця виміру з прикладу в hint («100 мм» → «мм»); без однозначної одиниці — порожньо."""
    units = _hint_unit_spellings(spec)
    return next(iter(units.values())) if len(units) == 1 else ""


def measure_number(value: str | None) -> float | None:
    """«3 мм» → 3.0: число виміру без одиниці; порожнє чи не вимір — None."""
    match = _MEASURE_VALUE.fullmatch(value) if value else None
    number = canonical_number(match.group(1)) if match else None
    return float(number) if number is not None else None


# Група `(\d+)` бере ціле: у «1,8 мм» вона знайде «8». Дробова частина — загальний запис числа.
def _widen_number(pattern: str) -> str:
    return widen_number_groups(pattern)


def _value_number(value: str) -> str | None:
    found = [item.replace(",", ".") for item in _NUMBER.findall(value)]
    return found[0] if len(found) == 1 else None


# Одиниця — літери, можливо «/літери» чи «.літери» і степінь: «мм», «кг/м³», «кв.м», «m2»; не «x2050x3050».
_UNIT_SHAPE = re.compile(r"[^\W\d_]+(?:[/.][^\W\d_]+)?[23³²]?")


def _hint_unit_spellings(spec: FieldSpec) -> dict[str, str]:
    """Одиниці з прикладів у hint («100 мм», «140 кг/м³»): ключ порівняння → написання з hint."""
    found: dict[str, str] = {}
    for match in re.finditer(rf"{_NUMBER.pattern}\s*([^\W\d][\w/.³²]*)", spec.hint):
        unit = match.group(1).strip(".")
        if len(unit) >= 2 and _UNIT_SHAPE.fullmatch(unit):
            found.setdefault(_unit_key(unit), unit)
    return found


def _unit_key(text: str) -> str:
    """Ключ порівняння одиниць: регістр, ³/² як 3/2, латиниця/кирилиця-двійники («мм» = «mm»)."""
    return fold_twins(_fold_powers(text.strip()))


def _fold_powers(text: str) -> str:
    return text.replace("³", "3").replace("²", "2")


def _keep(
    catalog: Catalog,
    patterns: ValuePatterns,
    marks: RowMarks,
    field: str,
    text: str,
    idx: int,
    rule: tuple[str, str, bool],
    given_up: pl.Series | None,
) -> tuple[str, str]:
    """Загальний патерн зберігаємо лише якщо він однозначно закриває цей рядок.

    Інакше (і коли рішення лише для цього рядка) — точний збіг: короткий рядок — regex `^…$` у
    patterns.yml, довгий — хеш у rows.yml. «Значення немає» — завжди хеш у rows.yml."""
    pattern, value, only_row = rule
    if value == EMPTY_VALUE:
        marks.add_field(field, text)
        return "rows.yml#null", value
    if not only_row:
        trial = _replay_keeping(
            catalog, [*patterns.rules(field), (pattern, value)], given_up, marks.field_marks(field)
        )
        if bool(trial.settled[idx]):
            patterns.add(field, value, pattern)
            return pattern, value
    if is_template(value):
        value = extract_values(pl.Series([text]), pattern, value)[0] or value
    exact = literal_pattern(text)
    if is_bulky_pattern(exact):
        marks.add_field(field, text, value)
        return "rows.yml#exact", value
    patterns.add(field, value, exact)
    return exact, value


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
    text: str = "",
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
            row=clip(text, _ROW_CHARS, mode=ClipMode.ENDS) if text else "",
        )
    )


_ROW_CHARS = 100  # скільки символів рядка показати в лозі (початок і кінець)


def _attach(
    frame: pl.DataFrame, catalog: Catalog, ledger: Ledger, spec: FieldSpec, fallback: pl.Series
) -> tuple[pl.DataFrame, pl.Series]:
    """Колонка характеристики: рішення правил; де його немає — значення з research (`fallback`).

    Повертає фрейм і маску рядків, узятих із research (у книзі вони жовті)."""
    values = pl.DataFrame({"key": ledger.texts, "value": ledger.values, "fallback": fallback})
    joined = catalog.keys.to_frame().join(values, on="key", how="left", maintain_order="left")
    decided = pl.col("value").is_not_null() & (pl.col("value") != EMPTY_VALUE)
    chosen = (
        pl.when(decided)
        .then(pl.col("value"))
        .when(pl.col("fallback").is_not_null())
        .then(pl.col("fallback"))
        .otherwise(None)
    )
    column = joined.select(chosen.alias(spec.name)).to_series()
    researched = joined.select((~decided & pl.col("fallback").is_not_null()).alias("r")).to_series()
    return _with_column(frame, spec, column), researched


def _put_column(frame: pl.DataFrame, catalog: Catalog, spec: FieldSpec, values: pl.Series) -> pl.DataFrame:
    """Колонка характеристики зі значень по унікальних описах (похідні поля)."""
    return _with_column(frame, spec, _by_row(catalog, values, spec.name))


def _with_column(frame: pl.DataFrame, spec: FieldSpec, column: pl.Series) -> pl.DataFrame:
    if spec.is_measure:  # у таблиці — число; одиниця в назві колонки (стан із «3 мм» лишається в patterns)
        column = pl.Series(
            measure_column(spec), [measure_number(value) for value in column.to_list()], dtype=pl.Float64
        )
    return frame.drop(spec.name, column.name, strict=False).with_columns(column.alias(column.name))


def _waiting(catalog: Catalog, pending: PendingStore | None, field: str) -> pl.Series | None:
    """Маска описів, чия пропозиція моделі чекає review (None — таких немає)."""
    keys = list(pending.data.get(field, {})) if pending is not None else []
    if not keys:
        return None
    return row_keys(catalog.texts).is_in(keys).alias("given_up")


def _stats(
    spec: FieldSpec,
    catalog: Catalog,
    ledger: Ledger,
    patterns: ValuePatterns,
    marks: RowMarks,
    stale: int,
    dropped: tuple[str, ...] = (),
    waiting: pl.Series | None = None,
) -> FieldStats:
    settled = ledger.settled
    empty_mask = settled & (ledger.values == EMPTY_VALUE)
    counts = ledger.counts
    held = ~settled & waiting if waiting is not None else ~settled & False
    return FieldStats(
        name=spec.name,
        filled=int(counts.filter(settled & ~empty_mask).sum() or 0),
        empty=int(counts.filter(empty_mask).sum() or 0),
        undecided=int(counts.filter(~settled & ~held).sum() or 0),
        waiting=int(counts.filter(held).sum() or 0),
        patterns=sum(len(p) for p in patterns.data.get(spec.name, {}).values())
        + sum(len(h) for h in marks.field_marks(spec.name).values()),
        uniques=len(catalog.texts),
        stale=stale,
        dropped=dropped,
    )
