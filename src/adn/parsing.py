"""`parse`: витягує характеристики з поля опису (по одній, цикл до вичерпання рядків)."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass

import polars as pl

from adn.config import INCLUDE_COLUMN, RESERVED_COLUMNS, FieldSpec, MarketConfig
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
)
from adn.llm import LLMClient
from adn.prompts import extract_system, verify_prompt, verify_system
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
    escape_literal,
    extract_values,
    fold_confusables,
    fold_twins,
    full_pattern,
    has_digits,
    is_bulky_pattern,
    is_literal_pattern,
    is_template,
    literal_pattern,
    match_mask,
    mixed_numbers,
    narrow_digits,
    row_keys,
    twin_classes,
)
from adn.schemas import ExtractAnswer, RecheckRequest, ResponseError, VerifyAnswer, parse_answer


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


@dataclass(frozen=True)
class ParseResult:
    frame: pl.DataFrame  # той самий файл + колонка на кожну характеристику
    scope_rows: int  # рядків, що розбирались (include = true або без колонки include)
    stats: list[FieldStats]


_TOKEN = re.compile(r"[\w/]+", re.UNICODE)

# Ознаки закритого поля: слова конфігу (приймаються одразу) і збережені патерни інших полів.
Cues = tuple[set[str], list[tuple[str, str]]]

_NULL_RECHECK = (
    "value null: подумай ще раз. Якщо сам товар у рядку має ознаку дозволеного значення — за описом "
    "ринку чи за твоїм знанням ринку, — поверни його. Не вгадуй. Якщо ознаки немає — знову поверни null."
)
_WHY_NULL_RECHECK = "модель відповіла «немає» — попрошено перевірити ще раз"
# Ознака закритого значення — сам товар (слово, скорочення, вид), а не число чи чужа характеристика.
_NOT_ITEM_CUE = "pattern має захоплювати ознаку самого товару (слово, скорочення, вид товару), а не "
_CUE_IS_NUMBER = _NOT_ITEM_CUE + "число, кількість чи розмір. Якщо такої ознаки в рядку немає — поверни null."
_CUE_IS_FOREIGN = (
    _NOT_ITEM_CUE + "фрагмент іншої характеристики ({shown}). Якщо такої ознаки в рядку немає — поверни null."
)
_WHY_CUE_IS_NUMBER = "ознака — лише число чи розмір, а не сам товар"
_WHY_CUE_IS_FOREIGN = "ознака належить іншій характеристиці ({shown})"
_BULKY_PATTERN = (
    "pattern копіює рядок або довший за 80 символів. Залиш лише сталу ознаку цього "
    "значення (слова самого value / еквівалентні написання), без складу й специфікацій, виробника, "
    "кількості та інших характеристик."
)
_WHY_BULKY = "шаблон копіює рядок замість короткої ознаки"
_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
_LETTERS = re.compile(r"[^\W\d_]{2,}", re.UNICODE)
_QUANTIFIER = re.compile(r"\{[^}]*\}")
_UNIT_POWER = re.compile(r"(?<=[^\W\d_])[23](?!\d)")  # степінь одиниці (м3, m2), не число
_CHARCLASS = re.compile(r"\[[^\]]*\]")
_MEASURE_BAD_NUMBER = (
    "value для measure має містити рівно одне число (як приклад у MEANING). "
    "Кілька чисел або жодного — поверни null."
)
_WHY_BAD_NUMBER = "значення — не одне число з одиницею"
_MEASURE_ONE_GROUP = (
    "pattern для measure: візьми число в ОДНУ групу (…), напр. `(\\d+(?:[.,]\\d+)?)\\s*<одиниця>` або "
    "`\\d+x\\d+x(\\d+)`; решта дужок — (?:…). Число з групи стане значенням кожного рядка, де збігся pattern."
)
_WHY_ONE_GROUP = "шаблон не виділяє рівно одне число групою (…)"
_MEASURE_NEED_CONTEXT = (
    "pattern для measure має прив'язати число до одиниці, до слова-мітки цієї характеристики або до "
    "сусідніх чисел розміру (напр. `\\d+x\\d+x(\\d+)` чи `(\\d+,\\d+)/\\d+/\\d+`), а не брати саме число."
)
_WHY_NEED_CONTEXT = "число в шаблоні не прив'язане ні до одиниці, ні до мітки, ні до запису розміру"
_MEASURE_EXTRA_WORDS = (
    "pattern для measure тримає число лише словом (бренд, лінійка, інша характеристика), без одиниці "
    "чи розміру. Прив'яжи число до одиниці або до запису розміру."
)
_WHY_EXTRA_WORDS = "число тримається лише за слово (марка, кількість, інша ознака), без одиниці чи розміру"
_MEASURE_SEVERAL = (
    "у рядку кілька різних чисел, записаних так само, як збіг pattern ({shown}). Якщо це справді "
    "кілька значень цієї характеристики — поверни value null. Інакше звузь pattern до запису саме "
    "цієї характеристики (одиниця, роздільники, сусідні слова), щоб інші числа він не брав."
)
_WHY_SEVERAL = "у рядку кілька чисел, записаних так само ({shown})"
# Будь-яке число в тексті шаблону: «3», «3\.00», «0,5».
_PATTERN_NUMBER = re.compile(r"(?<![\\{\d])\d+(?:(?:\\\.|[.,])\d+)?(?![\d}])")


def _evidence_tokens(config: MarketConfig, spec: FieldSpec) -> set[str]:
    """Слова, якими опис ринку й перелік значень називають ознаку: такий збіг приймається одразу."""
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
    return any(_related_token(part, token) for part in parts for token in long)


def _related_token(part: str, token: str) -> bool:
    """Ознака з опису ринку збігається з фрагментом, включно з відмінком (спільні перші 4 літери)."""
    if part == token or token.startswith(part) or part.startswith(token):
        return True
    return len(part) >= 4 and len(token) >= 4 and part[:4] == token[:4]


_ANY_LETTER = re.compile(r"[^\W\d_]", re.UNICODE)
_UNIT_AFTER_NUMBER = re.compile(r"\d[.,]?\s*[^\W\d_]+", re.UNICODE)


def _weak_evidence(
    matched: str, text: str, foreign: list[tuple[str, str]], evidence: set[str]
) -> tuple[str, str] | None:
    """Чому збіг не є ознакою закритого значення (None — є).

    Конфіг — бриф, а не межа: ознаку, якої в ньому немає, модель визначає сама. Рушій відкидає лише
    те, що ознакою товару не буває за будовою: збіг без слова (число, кількість, розмір) і збіг, який
    цілком покриває збережений патерн іншої характеристики (бренд, лінійка). Ознака, названа в конфігу,
    приймається завжди."""
    if _evidence_supported(matched, evidence):
        return None
    if not _ANY_LETTER.search(_UNIT_AFTER_NUMBER.sub(" ", matched)):  # «д/с» — ознака, «500 г» — ні
        return _CUE_IS_NUMBER, _WHY_CUE_IS_NUMBER
    start = text.find(matched)
    if start < 0:
        return None
    end = start + len(matched)
    row = pl.Series([text])
    for field, pattern in foreign:
        other = row.str.extract(full_pattern(pattern), 0)[0]
        if not other:
            continue
        at = text.find(other)
        if at <= start and end <= at + len(other):
            shown = f"{field}: «{other}»"
            return _CUE_IS_FOREIGN.format(shown=shown), _WHY_CUE_IS_FOREIGN.format(shown=shown)
    return None


def _foreign_patterns(
    config: MarketConfig, spec: FieldSpec, patterns: ValuePatterns
) -> list[tuple[str, str]]:
    """Збережені загальні патерни інших характеристик (поле, патерн): їхні збіги — не ознака цього поля."""
    return [
        (other.name, pattern)
        for other in config.field_specs()
        if other.name != spec.name
        for pattern, value in patterns.rules(other.name)
        if value != EMPTY_VALUE and not is_literal_pattern(pattern)
    ]


def _matched_text(text: str, pattern: str) -> str:
    extracted = pl.Series([text]).str.extract(full_pattern(pattern), 0)
    return str(extracted[0] or "")


def replay(
    catalog: Catalog,
    rules: list[tuple[str, str]],
    exact_rows: dict[str, set[str]] | None = None,
    no_evidence: pl.Series | None = None,
    secondary: list[tuple[str, str]] | None = None,
) -> Ledger:
    """Значення — чиста функція від patterns.yml, порядок патернів нічого не вирішує.

    Рядок отримує конкретне значення лише коли збігається рівно одне. Немає збігу або
    кілька різних значень — рядок лишається невирішеним, його знову питають у LLM.
    Точний патерн повного рядка сильніший за загальний. Точне «значення немає» для повного
    рядка теж сильніше за загальний патерн: підтверджену відсутність ознаки нічим не перекрити.
    Порожнє значення без точного рядка закриває лише рядки, де не збіглось жодне конкретне.
    `exact_rows` — значення → хеші рядків (rows.yml): точні рішення для довгих рядків, яких не
    зберігаємо як regex-копію. Діють як точний патерн; порожнє значення — як точне «значення немає».
    `no_evidence` — рядки, де ознаки взагалі немає (measure без числа біля одиниці): слабке
    «значення немає» без виклику LLM і без запису в rows.yml.
    `secondary` — запасні патерни (secondary_patterns.yml): відповідь моделі, ширша за свій рядок.
    Діють лише там, де не збігся жоден інший патерн чи точне рішення, і лише слабко — нове
    загальне правило їх перекриває без конфлікту.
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

    if secondary:
        free = (exact_count == 0) & (general_count == 0) & ~exact_empty
        backup = [
            pl.select(pl.when(free).then(extract_values(ledger.texts, pattern, value))).to_series()
            for pattern, value in secondary
        ]
        _count, backup_value = _unique_choice(backup, n)
        ledger.settle_values(backup_value, weak=True)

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
    secondary: list[tuple[str, str]] | None = None,
) -> Ledger:
    ledger = replay(catalog, rules, exact_rows, no_evidence, secondary)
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
    secondary: ValuePatterns | None = None,
    pending: PendingStore | None = None,
) -> ParseResult:
    marks = marks if marks is not None else RowMarks(None)
    if secondary is None:
        secondary = ValuePatterns(patterns.path.with_name(SECONDARY_FILE)).load()
    pending = pending if pending is not None else PendingStore(None)
    specs = _select_specs(config, only)
    _check_columns(specs, column)
    scope = include_scope(frame)
    catalog = build_catalog(frame, column, scope, catalog_key=options.catalog_key)
    dropped = {spec.name: _drop_disallowed(spec, patterns, marks) for spec in specs}
    for spec in specs:
        if spec.is_measure:  # значення попередніх запусків — в один запис («3мм» → «3 мм»)
            patterns.rename_values(spec.name, lambda value, s=spec: measure_format(value, s))
            marks.rename_field_values(spec.name, lambda value, s=spec: measure_format(value, s))
    stale = {spec.name: _stale_exact(catalog, patterns, marks, spec.name) for spec in specs}
    no_cue = {spec.name: _no_cue_rows(catalog.texts, spec) for spec in specs}
    # Закриті поля — останніми: їхні ознаки перевіряються на збіги вже знайдених вільних полів
    # (бренд, лінійка), тож від порядку полів у конфігу це не залежить. Колонки — в порядку конфігу.
    for spec in sorted(specs, key=lambda s: s.is_closed):
        _run_field(
            catalog,
            config,
            spec,
            llm,
            patterns,
            options,
            on_step,
            marks,
            no_cue[spec.name],
            secondary,
            pending,
        )

    out = frame
    stats: list[FieldStats] = []
    for spec in specs:
        rules, field_marks = patterns.rules(spec.name), marks.field_marks(spec.name)
        absent = _learned_absent(catalog.texts, rules, field_marks, no_cue[spec.name])
        final = replay(catalog, rules, field_marks, absent, secondary.rules(spec.name))
        pending.drop(spec.name, row_keys(final.texts.filter(final.settled)).to_list())
        out = _attach(out, catalog, final, spec)
        stats.append(_stats(spec, catalog, final, patterns, marks, stale[spec.name], dropped[spec.name]))
    return ParseResult(frame=out, scope_rows=catalog.total_rows, stats=stats)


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


# Скільки інших рядків показати моделі, перш ніж зберегти шаблон measure (різні записи розміру).
VERIFY_SAMPLES = 8
_VERIFY_CONTEXT = 70  # символів опису з кожного боку від збігу


class _Verifier:
    """Друга думка LLM про шаблон measure: число з групи (…) — та сама характеристика на інших рядках?

    Детермінована перевірка бачить лише ROW; шаблон `\\d+x\\d+x(\\d+)` може бути правильним для
    одного запису розміру й брати довжину в іншому. Один виклик на шаблон, не на рядок."""

    def __init__(self, llm: LLMClient, config: MarketConfig, spec: FieldSpec) -> None:
        self.llm = llm
        self.system = verify_system(config, spec)
        self.calls = 0

    def __call__(self, ledger: Ledger, text: str, pattern: str, stored: str) -> None:
        samples = _verify_samples(ledger, text, pattern, stored)
        if not samples:
            return
        wrong = self._ask(samples)
        if not wrong:
            return
        shown = "; ".join(f"«{samples[i - 1][0]}» → {samples[i - 1][1]}" for i in wrong[:3])
        raise ResponseError(
            f"pattern бере не те число на інших рядках: {shown}. Зроби pattern специфічним для "
            "запису в ROW (роздільники, кількість цифр, одиниця), щоб він їх не зачіпав.",
            f"перевірка на інших рядках: шаблон бере там не те число ({shown})",
        )

    def _ask(self, samples: list[tuple[str, str]]) -> list[int]:
        for _attempt in range(2):
            raw = self.llm.generate(system=self.system, prompt=verify_prompt(samples), schema=VerifyAnswer)
            self.calls += 1
            try:
                answer = parse_answer(VerifyAnswer, raw)
            except ResponseError:
                continue
            return sorted({i for i in answer.wrong if 1 <= i <= len(samples)})
        raise ResponseError(
            "перевірку шаблону на інших рядках не вдалося виконати; спробуй вужчий pattern",
            "перевірка на інших рядках не дала відповіді",
        )


def _verify_samples(ledger: Ledger, text: str, pattern: str, stored: str) -> list[tuple[str, str]]:
    """Інші рядки, які шаблон заповнив би: по одному на кожен запис збігу (цифри → 9).

    Спершу — числа, найдальші за порядком від числа в ROW (довжина замість товщини в іншому
    записі розміру): саме там шаблон помиляється, а типові рядки мало що перевіряють."""
    values = extract_values(ledger.texts, pattern, stored)
    open_rows = values.is_not_null() & (~ledger.settled | ledger.weak) & (ledger.texts != text)
    open_rows = open_rows.fill_null(False)
    matched = ledger.texts.str.extract(full_pattern(pattern), 0)
    own = _magnitude(extract_values(pl.Series([text]), pattern, stored)[0])
    by_shape: dict[str, tuple[float, int]] = {}
    for i in open_rows.arg_true().to_list():
        found = matched[i]
        if not found:
            continue
        shape = re.sub(r"\d", "9", found) + "→" + values[i]
        if shape not in by_shape:
            by_shape[shape] = (abs(_magnitude(values[i]) - own), i)
    ranked = sorted(by_shape.values(), key=lambda item: -item[0])[:VERIFY_SAMPLES]
    samples: list[tuple[str, str]] = []
    for _distance, i in ranked:
        row, found = ledger.texts[i], matched[i]
        start = row.find(found)
        if start < 0:
            continue
        end = start + len(found)
        before = row[max(0, start - _VERIFY_CONTEXT) : start]
        fragment = f"{before}[[{found}]]{row[end : end + _VERIFY_CONTEXT]}"
        samples.append((" ".join(fragment.split()), values[i]))
    return samples


def _magnitude(value: str | None) -> float:
    """Порядок числа у значенні (log10): 3000 далеко від 100, 120 — близько."""
    number = _value_number(value or "")
    return math.log10(float(number) + 1) if number else 0.0


# «1.500,6000», «1 875,75»: розряди крапкою чи пробілом, кома — десяткові.
_GROUPED_NUMBER = r"\d{1,3}(?:[. \u00a0\u202f]\d{3})+,\d+"
_UNIT_POWERS = {"²": "[2²]", "³": "[3³]"}
_SEED_WINDOW = 30  # символів поруч зі збігом, у яких шукається запис розміру


def _unit_anchored(unit: str) -> re.Pattern[str]:
    """«(число) одиниця»: число прямо перед одиницею з hint, що не є початком складнішої («кг/м³», «мм2»)."""
    body = twin_classes(escape_literal(unit))
    for char, charclass in _UNIT_POWERS.items():
        body = body.replace(char, charclass)
    return re.compile(rf"({_GROUPED_NUMBER}|{_NUMBER.pattern})\s*{body}(?:[^\w/]|$)", re.IGNORECASE)


def _unit_numbers(text: str, anchored: re.Pattern[str]) -> list[str]:
    """Числа біля одиниці в записі (без розмірів і кодів): лише підказка моделі, не значення."""
    found: dict[str, None] = {}
    for match in anchored.finditer(text):
        raw = match.group(1)
        if re.match(r"0\d", raw):  # «06102», «000» — артикул чи код, не вимір
            continue
        if re.fullmatch(_GROUPED_NUMBER, raw):
            raw = re.sub(r"[. \u00a0\u202f]", "", raw)
        window = text[max(0, match.start() - _SEED_WINDOW) : match.end() + _SEED_WINDOW]
        number = canonical_number(raw)
        if number is not None and not _in_size_record(window, raw):
            found[number] = None
    return list(found)


def _unit_candidates(text: str, spec: FieldSpec) -> list[str]:
    """Числа біля одиниць з hint для підказки в промпті; рушій значення не обирає."""
    if not spec.is_measure:
        return []
    found: dict[str, None] = {}
    for unit in _hint_unit_spellings(spec).values():
        found.update(dict.fromkeys(_unit_numbers(text, _unit_anchored(unit))))
    return list(found)


def _run_field(
    catalog: Catalog,
    config: MarketConfig,
    spec: FieldSpec,
    llm: LLMClient,
    patterns: ValuePatterns,
    options: LoopOptions,
    on_step: StepCallback | None,
    marks: RowMarks,
    no_cue: pl.Series | None = None,
    secondary: ValuePatterns | None = None,
    pending: PendingStore | None = None,
) -> None:
    given_up: pl.Series | None = None
    system = extract_system(config, spec)
    verify = _Verifier(llm, config, spec) if spec.is_measure else None
    used = 0
    while True:
        ledger = _replay_field(catalog, patterns, marks, spec.name, given_up, no_cue, secondary)
        idx = ledger.pick(options.pick)
        if idx is None or used >= options.max_calls:
            break
        text = ledger.texts[idx]
        before = ledger.settled
        known = patterns.known_values(spec.name) if not spec.is_closed else []
        null_gate = [False]
        evidence = _evidence_tokens(config, spec)
        foreign = _foreign_patterns(config, spec, patterns) if spec.is_closed else []
        asked: Asked[tuple[str, str]] = ask(
            llm,
            system=system,
            text=text,
            similar=ledger.similar(
                idx, options.examples, prompt_chars=options.prompt_chars, clip_mode=options.clip_mode
            ),
            schema=ExtractAnswer,
            validate=lambda a, t=text, s=spec, current=ledger, gate=null_gate, cues=(evidence, foreign): (
                _validate(a, t, s, current, gate, cues, verify)
            ),
            retries=options.retries,
            known_values=known,
            hints=_unit_candidates(text, spec),
            prompt_chars=options.prompt_chars,
            clip_mode=options.clip_mode,
        )
        used += asked.calls + (verify.calls if verify else 0)
        if verify:
            verify.calls = 0
        rule, kind, note = asked.answer, "pattern", _retry_note(asked)
        if rule is None and secondary is not None:
            backup = _secondary_rule(asked, text, spec, ledger, (evidence, foreign))
            trial = (
                _replay_keeping(
                    catalog,
                    patterns.rules(spec.name),
                    given_up,
                    marks.field_marks(spec.name),
                    None,
                    [*secondary.rules(spec.name), backup],
                )
                if backup
                else None
            )
            if backup and trial is not None and bool(trial.settled[idx]):
                secondary.add(spec.name, backup[1], backup[0])
                ledger = _replay_field(catalog, patterns, marks, spec.name, given_up, no_cue, secondary)
                given_up = ledger.given_up
                why = asked.rejected[-1][1] if asked.rejected else ""
                note = f"{why}; запасний шаблон: лише для рядків, яких не покриває інший патерн"
                shown = _shown_value(text, backup[0], backup[1])
                fresh = _fresh(before, ledger)
                _emit(on_step, llm, ledger, spec, "secondary", backup[0], shown, fresh, note, text)
                continue
        if rule is None:
            # Значення без ознаки самого товару не зберігаємо: це здогад.
            rule = (
                None
                if _discard_guess(asked.error)
                else _fallback(asked.partial, text, spec, ledger, (evidence, foreign))
            )
            if rule:
                why = asked.rejected[-1][1] if asked.rejected else ""
                kind, note = (
                    "anchor",
                    f"патерн моделі відхилено ({why}); збережено слово самого значення",
                )
            else:
                # Зірвана відповідь — не «ознаки немає»: рядок лишається невирішеним.
                ledger.give_up(idx)
                given_up = ledger.given_up
                queued = pending is not None and _queue_for_review(pending, asked, text, spec)
                _emit(
                    on_step,
                    llm,
                    ledger,
                    spec,
                    "unresolved",
                    "",
                    None,
                    (0, 0),
                    _unresolved_note(asked, queued),
                    text,
                )
                continue

        kept = _keep_if_unique(catalog, patterns, marks, spec.name, text, idx, rule, given_up)
        if kept is None:
            ledger.give_up(idx)
            given_up = ledger.given_up
            note = "шаблон не дає рядку одного значення, а довгий рядок як копію не зберігаємо"
            _emit(on_step, llm, ledger, spec, "unresolved", "", None, (0, 0), f"{note}; {_NEXT_RUN}", text)
            continue
        pattern, value = kept
        if value == EMPTY_VALUE:
            kind = "null"
        elif pattern != rule[0]:
            kind = "exact"
            note = _join(note, "шаблон дав би рядку кілька значень — значення збережено лише для цього рядка")
        ledger = _replay_field(catalog, patterns, marks, spec.name, given_up, no_cue, secondary)
        if not bool(ledger.settled[idx]):
            ledger.give_up(idx)
        given_up = ledger.given_up
        shown = _shown_value(text, pattern, value)
        visible = pattern if kind in {"pattern", "anchor"} else ""
        _emit(on_step, llm, ledger, spec, kind, visible, shown, _fresh(before, ledger), note, text)


_NEXT_RUN = "рядок лишається без значення; наступний запуск спитає його знову"
_NEXT_REVIEW = "рядок лишається без значення; пропозицію моделі додано в pending.yml (команда review)"
SECONDARY_FILE = "secondary_patterns.yml"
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


def _secondary_rule(
    asked: Asked[tuple[str, str]], text: str, spec: FieldSpec, ledger: Ledger, cues: Cues
) -> tuple[str, str] | None:
    """Модель наполягла на патерні, який відхилено лише через вже вирішені рядки.

    Тоді він годиться як запасний: значення від моделі, а рушій лише обмежує, де воно діє
    (рядки без іншого збігу). Measure сюди не йде: там конфлікт означає інше число."""
    if spec.is_measure or not asked.rejected or not asked.rejected[-1][1].startswith(_WHY_CLASH):
        return None
    answer = asked.partial
    if not isinstance(answer, ExtractAnswer) or not answer.pattern:
        return None
    try:
        value = normalize_value(answer.value, spec)
        if value == EMPTY_VALUE or is_bulky_pattern(answer.pattern):
            return None
        return _accept_pattern(answer.pattern, value, text, spec, ledger, cues, allow_clash=True)
    except ResponseError:
        return None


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
    answer: ExtractAnswer,
    text: str,
    spec: FieldSpec,
    ledger: Ledger,
    null_gate: list[bool],
    cues: Cues,
    verify: Callable[[Ledger, str, str, str], None] | None = None,
) -> tuple[str, str]:
    value = normalize_value(answer.value, spec)
    if spec.is_measure:
        value = measure_format(value, spec)
    if value == EMPTY_VALUE:
        if spec.is_closed and not null_gate[0]:
            null_gate[0] = True
            raise RecheckRequest(_NULL_RECHECK, _WHY_NULL_RECHECK)
        # «Немає значення» не узагальнюється: лише ідентичний (повний) рядок, патерн моделі ігнорується.
        return literal_pattern(text), value
    pattern = clean_pattern(answer.pattern)
    if is_bulky_pattern(pattern):
        if spec.is_measure:
            raise ResponseError(_BULKY_PATTERN, _WHY_BULKY)
        anchor = _anchor_from_value(value, text)
        if anchor is None:
            raise ResponseError(_BULKY_PATTERN, _WHY_BULKY)
        return _accept_pattern(anchor, value, text, spec, ledger, cues)
    return _accept_pattern(pattern, value, text, spec, ledger, cues, verify)


def _accept_pattern(
    pattern: str,
    value: str,
    text: str,
    spec: FieldSpec,
    ledger: Ledger,
    cues: Cues,
    verify: Callable[[Ledger, str, str, str], None] | None = None,
    *,
    allow_clash: bool = False,
) -> tuple[str, str]:
    """Патерн має компілюватись, збігатися з рядком і не переписувати чужі значення
    (`allow_clash` — для запасного шаблону, що чужих значень не торкається за побудовою).

    Повертає (патерн, значення для patterns.yml): для measure з групою (…) — шаблон «{} мм»."""
    pattern = clean_pattern(pattern)
    if spec.is_measure:
        pattern = _widen_number(pattern)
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
    stored = value
    if spec.is_measure:
        _reject_if_not_measure(pattern, value, text, spec)
        if capture_groups(pattern) == 1:
            stored = _measure_template(value)
    if spec.is_closed:
        matched = _matched_text(text, pattern)
        weak = _weak_evidence(matched, text, cues[1], cues[0]) if matched else None
        if weak:
            raise ResponseError(*weak)
    if not spec.is_closed and has_digits(value) and not is_template(stored):
        mixed = mixed_numbers(ledger.texts, pattern)
        if mixed:
            shown = ", ".join(f"«{m}»" for m in mixed)
            raise ResponseError(
                f"pattern збігається з фрагментами з різними числами ({shown}), тож конкретне "
                f"значення {value!r} не підійде всім. Зафіксуй у pattern конкретне число для цього значення.",
                f"шаблон охоплює різні числа ({shown}), а значення одне — {value}",
            )
    try:
        if not allow_clash:
            _reject_if_clashes(ledger, pattern, stored)
        if verify is not None and is_template(stored):
            verify(ledger, text, pattern, stored)
    except ResponseError:
        if not is_template(stored):
            raise
        # Шаблон зачепив чужий запис розміру: звужуємо `\d+` до кількості цифр у ROW —
        # детерміновано, без ще одного питання про патерн. Звужений перевіряється заново.
        narrowed = narrow_digits(pattern, text)
        if narrowed is None or narrowed == pattern:
            raise
        return _accept_pattern(narrowed, value, text, spec, ledger, cues, verify)
    return pattern, stored


def _measure_template(value: str) -> str:
    """«50 мм» → «{} мм»: число підставляється з групи патерна для кожного рядка."""
    match = _NUMBER.search(value)
    assert match is not None  # перевірено в _reject_if_not_measure
    return value[: match.start()] + VALUE_SLOT + value[match.end() :]


_MEASURE_VALUE = re.compile(r"\s*(\{\}|\d+(?:[.,]\d+)?)\s*(.*?)\s*")


def measure_format(value: str, spec: FieldSpec) -> str:
    """Один запис виміру: «3мм», «3,00 MM» → «3 мм» (число канонічне, одиниця — як у прикладі hint).

    Без цього «3мм» і «3 мм» — різні значення: таблиця розходиться, а патерни конфліктують."""
    match = _MEASURE_VALUE.fullmatch(value)
    if value == EMPTY_VALUE or match is None:
        return value
    number, unit = match.groups()
    if number != VALUE_SLOT:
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


def measure_number(value: str | None) -> float | None:
    """«3 мм» → 3.0: число виміру без одиниці; порожнє чи не вимір — None."""
    match = _MEASURE_VALUE.fullmatch(value) if value else None
    number = canonical_number(match.group(1)) if match else None
    return float(number) if number is not None else None


# Група `(\d+)` бере ціле: у «1,8 мм» вона знайде «8». Дробова частина — загальний запис числа.
_INTEGER_GROUP = "(\\d+)"
_NUMBER_GROUP = "(\\d+(?:[.,]\\d+)?)"


def _widen_number(pattern: str) -> str:
    return pattern.replace(_INTEGER_GROUP, _NUMBER_GROUP)


def _norm_number(raw: str) -> str:
    return raw.replace(",", ".")


def _numbers(text: str) -> list[str]:
    return [_norm_number(item) for item in _NUMBER.findall(text)]


def _value_number(value: str) -> str | None:
    found = _numbers(value)
    if len(found) != 1:
        return None
    return found[0]


def _hint_words(spec: FieldSpec) -> set[str]:
    """Слова-мітки виміру: з hint і з назви самого поля (назва поля — теж частина брифу).

    Літери-двійники зведено до латиниці: «мм» у hint і «mm» у рядку — одне слово."""
    text = f"{spec.name} {spec.hint}"
    tokens = _TOKEN.findall(text)
    return {
        fold_twins(token) for token in tokens if len(token) >= 2 and any(char.isalpha() for char in token)
    }


def _pattern_numbers(pattern: str) -> list[str]:
    stripped = _QUANTIFIER.sub(" ", pattern)
    stripped = _CHARCLASS.sub(" ", stripped)
    stripped = re.sub(r"\\d", " ", stripped).replace("\\.", ".")
    stripped = _UNIT_POWER.sub("", stripped)
    return [canonical_number(item) or item for item in _numbers(stripped)]


def _letter_words(source: str) -> list[str]:
    plain = re.sub(r"\\[A-Za-z]", " ", source)
    plain = re.sub(r"\\.", " ", plain)
    return [fold_twins(word) for word in _LETTERS.findall(plain)]


def _word_allowed(word: str, hint: set[str]) -> bool:
    if word in hint:
        return True
    if len(word) < 4:
        return any(word in token or token in word for token in hint)
    long = [token for token in hint if len(token) >= 3]
    return any(_related_token(word, token) for token in long)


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


def _hint_units(spec: FieldSpec) -> set[str]:
    return set(_hint_unit_spellings(spec))


def _unit_key(text: str) -> str:
    """Ключ порівняння одиниць: регістр, ³/² як 3/2, латиниця/кирилиця-двійники («мм» = «mm»)."""
    return fold_twins(_fold_powers(text.strip()))


def _fold_powers(text: str) -> str:
    return text.replace("³", "3").replace("²", "2")


def _measure_cues(spec: FieldSpec) -> set[str]:
    """Слова, біля яких у рядку стоїть число цієї характеристики: назва поля й одиниці з hint.

    Без прикладу в hint — усі слова hint (ширше, але безпечно)."""
    words = _hint_units(spec) or _hint_words(spec)
    words |= {fold_twins(token) for token in _TOKEN.findall(spec.name) if not token.isdigit()}
    return {_fold_powers(w) for w in words if len(w) >= 2}


_SIZE_SEP = r"\s*[x×*х]\s*"
_CHAIN_SEPS = (r"\s+", r"\s*/\s*")


def _in_size_record(matched: str, captured: str) -> bool:
    """Захоплене число — частина запису розміру: через «x/×/*» від іншого числа («3 x 2050 x 3050»)
    або серед трьох чисел через пробіл чи «/» («3,00 2050,00 3050,00», «0,49/522/3»). Лише слово
    поруч («листів 190») чи пара через «/» (дріб, «PET/PE») — ні."""
    if not captured:
        return False
    folded = matched.casefold()
    num = _NUMBER.pattern
    for found in re.finditer(rf"(?<![\d.,]){re.escape(captured.casefold())}(?!\d|[.,]\d)", folded):
        before, after = folded[: found.start()], folded[found.end() :]
        if re.search(rf"(?:^|\d){_SIZE_SEP}$", before) or re.match(rf"{_SIZE_SEP}(?:\d|$)", after):
            return True
        for sep in _CHAIN_SEPS:
            if (
                re.match(rf"{sep}{num}{sep}{num}", after)
                or re.search(rf"{num}{sep}{num}{sep}$", before)
                or (re.search(rf"{num}{sep}$", before) and re.match(rf"{sep}{num}", after))
            ):
                return True
    return False


def _matched_context(matched: str, captured: str | None) -> str:
    """Збіг без самого числа: слова, що тримають число (мітка, одиниця)."""
    return matched.replace(captured, " ", 1) if captured else matched


def _unit_after_number(matched: str, number: str, spec: FieldSpec) -> bool:
    """У збігу саме число value стоїть з одиницею з hint — сильна ознака, слово-мітка не важливе."""
    units = _hint_units(spec)
    if not units:
        return False
    alt = "|".join(re.escape(unit) for unit in sorted(units, key=len, reverse=True))
    folded = _unit_key(matched)
    wanted = canonical_number(number)
    return any(
        canonical_number(m.group(1)) == wanted
        for m in re.finditer(rf"({_NUMBER.pattern})\s*(?:{alt})", folded)
    )


# Скільки рядків без «число + одиниця» модель має підтвердити як null, перш ніж решту таких
# рядків поля не питати. Достатньо одного знайденого значення в такому рядку — і пропуску немає.
NO_CUE_PROBES = 3


def _replay_field(
    catalog: Catalog,
    patterns: ValuePatterns,
    marks: RowMarks,
    field: str,
    given_up: pl.Series | None,
    no_cue: pl.Series | None,
    secondary: ValuePatterns | None = None,
) -> Ledger:
    rules, field_marks = patterns.rules(field), marks.field_marks(field)
    absent = _learned_absent(catalog.texts, rules, field_marks, no_cue)
    backup = secondary.rules(field) if secondary is not None else None
    return _replay_keeping(catalog, rules, given_up, field_marks, absent, backup)


def _learned_absent(
    texts: pl.Series,
    rules: list[tuple[str, str]],
    field_marks: dict[str, set[str]],
    no_cue: pl.Series | None,
) -> pl.Series | None:
    """Рядки без «число + одиниця», які поле вже не питає в LLM — або None, якщо пропуску немає.

    Рішення — з даних, а не з конфігу: модель підтвердила null для NO_CUE_PROBES таких рядків
    і жодного разу не знайшла в такому рядку значення (як товщину в габариті «1200.600.100»).
    Чиста функція від patterns.yml і rows.yml, як і replay."""
    if no_cue is None or not no_cue.any():
        return None
    keys = row_keys(texts)
    for pattern, value in rules:
        if value != EMPTY_VALUE and (match_mask(texts, pattern) & no_cue).any():
            return None
    for value, hashes in field_marks.items():
        if value != EMPTY_VALUE and (keys.is_in(list(hashes)) & no_cue).any():
            return None
    confirmed = keys.is_in(list(field_marks.get(EMPTY_VALUE, set()))) & no_cue
    return no_cue if int(confirmed.sum()) >= NO_CUE_PROBES else None


def _no_cue_rows(texts: pl.Series, spec: FieldSpec) -> pl.Series | None:
    """Рядки, де біля назви поля чи одиниць з hint немає жодного числа (лише для measure)."""
    if not spec.is_measure:
        return None
    words = _measure_cues(spec)
    if not words:
        return None
    alt = "|".join(
        twin_classes(escape_literal(w)) + (r"\w*" if len(w) >= 5 and w.isalpha() else "")
        for w in sorted(words, key=len, reverse=True)
    )
    num = r"\d+(?:[.,]\d+)?"
    near = rf"(?i){num}\s*[-:=]?\s*(?:{alt})|(?:{alt})\s*[-:=]?\s*{num}"
    folded = texts.str.replace_all("³", "3").str.replace_all("²", "2")
    return ~folded.str.contains(near).fill_null(False)


def _same_record_numbers(pattern: str, number: str, text: str) -> list[str]:
    """Різні числа в рядку, записані так само, як збіг pattern (той самий запис, інше число).

    Шаблон з групою (…) — як є; точний шаблон («50\\s*мм», «0,50мм») узагальнюється: його число →
    будь-яке число того самого запису (ціле чи з тим самим роздільником). Лише так: числа розміру
    в тій самій одиниці («3.00мм 2050х3050мм») чи поріг митного опису («завтовшки більш як
    0,35 мм») — не друга товщина, якщо pattern їх не бере."""
    if capture_groups(pattern) == 0:
        wanted = canonical_number(number)

        def generalize(match: re.Match[str]) -> str:
            raw = match.group()
            if canonical_number(raw.replace("\\.", ".")) != wanted:
                return raw
            return "(" + re.sub(r"\d+", lambda _: r"\d+", raw) + ")"

        pattern = _PATTERN_NUMBER.sub(generalize, pattern)
        if capture_groups(pattern) != 1:
            return []
    full = full_pattern(pattern)
    matches = pl.Series([text]).str.extract_all(full)[0]
    if matches is None or len(matches) < 2:
        return []
    captured = pl.Series(matches, dtype=pl.String).str.extract(full, 1).to_list()
    found = dict.fromkeys(canonical_number(raw) for raw in captured if raw)
    return [item for item in found if item is not None]


def _reject_if_not_measure(pattern: str, value: str, text: str, spec: FieldSpec) -> None:
    number = _value_number(value)
    if number is None:
        raise ResponseError(_MEASURE_BAD_NUMBER, _WHY_BAD_NUMBER)
    hint = _hint_words(spec)
    groups = capture_groups(pattern)
    if groups > 1:
        raise ResponseError(_MEASURE_ONE_GROUP, _WHY_ONE_GROUP)
    matched = _matched_text(text, pattern)
    unit_tied = _unit_after_number(matched, number, spec)
    if groups == 1:
        captured = pl.Series([text]).str.extract(full_pattern(pattern), 1)[0]
        if canonical_number(captured) != canonical_number(number):
            raise ResponseError(
                f"група (…) у ROW захоплює «{captured or ''}», а value — {number}. "
                "Група має охоплювати саме число цієї характеристики.",
                f"шаблон бере в рядку «{captured or ''}», а модель назвала {number}",
            )
        sized = _in_size_record(matched, captured or "")
        labelled = any(
            _word_allowed(word, hint) for word in _letter_words(_matched_context(matched, captured))
        )
        if not (sized or unit_tied or labelled):
            raise ResponseError(_MEASURE_NEED_CONTEXT, _WHY_NEED_CONTEXT)
    else:
        sized = False
        if re.search(r"\\d", _CHARCLASS.sub(" ", pattern)):
            raise ResponseError(_MEASURE_ONE_GROUP, _WHY_ONE_GROUP)
        found = _pattern_numbers(pattern)
        wanted = canonical_number(number)
        if wanted not in found:
            raise ResponseError(_MEASURE_ONE_GROUP, _WHY_ONE_GROUP)
        if any(item != wanted for item in found):
            raise ResponseError(_MEASURE_ONE_GROUP, _WHY_ONE_GROUP)
        if not any(_word_allowed(word, hint) for word in _letter_words(pattern)):
            raise ResponseError(_MEASURE_ONE_GROUP, _WHY_ONE_GROUP)
    words = [word for word in _letter_words(pattern) + _letter_words(matched) if len(word) >= 4]
    # Слова поза MEANING лише звужують шаблон, якщо число вже прив'язане до розміру чи одиниці;
    # без цього слово-марка («Izovat 105») чи лічильне слово («листів 190») само стало б ознакою.
    extra = any(not _word_allowed(word, hint) for word in words)
    if extra and not sized and not unit_tied:
        raise ResponseError(_MEASURE_EXTRA_WORDS, _WHY_EXTRA_WORDS)
    several = _same_record_numbers(pattern, number, text)
    if len(several) > 1:
        shown = ", ".join(several)
        raise ResponseError(_MEASURE_SEVERAL.format(shown=shown), _WHY_SEVERAL.format(shown=shown))


_WHY_CLASH = "шаблон змінив би вже вирішені рядки"


def _reject_if_clashes(ledger: Ledger, pattern: str, value: str) -> None:
    """Як filter: загальний патерн не може переписати вже вирішені рядки іншим значенням."""
    clash = ledger.clashes(extract_values(ledger.texts, pattern, value))
    if not clash:
        return
    shown = "; ".join(f"«{row}» уже {old or 'без значення'} (нове {new})" for row, old, new in clash)
    brief = "; ".join(f"{old or 'без значення'} → {new}" for _row, old, new in clash)
    raise ResponseError(
        f"pattern занадто широкий і збігається з рядками з іншим значенням: {shown}. "
        "Звузь патерн, щоб він їх не зачіпав.",
        f"{_WHY_CLASH} ({brief})",
    )


def _keep_if_unique(
    catalog: Catalog,
    patterns: ValuePatterns,
    marks: RowMarks,
    field: str,
    text: str,
    idx: int,
    rule: tuple[str, str],
    given_up: pl.Series | None,
) -> tuple[str, str] | None:
    """Загальний патерн зберігаємо лише якщо він однозначно закриває цей рядок.

    Інакше фіксуємо точний збіг: короткий рядок — regex `^…$` у patterns.yml, довгий — хеш у
    rows.yml (копію довгого опису як regex не пишемо). «Значення немає» — завжди хеш у rows.yml.
    """
    pattern, value = rule
    if value == EMPTY_VALUE:
        marks.add_field(field, text)
        return "rows.yml#null", value
    if is_bulky_pattern(pattern):
        return None
    trial = _replay_keeping(
        catalog, [*patterns.rules(field), (pattern, value)], given_up, marks.field_marks(field)
    )
    if bool(trial.settled[idx]):
        patterns.add(field, value, pattern)
        return pattern, value
    if is_template(value):
        value = extract_values(pl.Series([text]), pattern, value)[0]
    exact = literal_pattern(text)
    if is_bulky_pattern(exact):
        # Довгий рядок — точне рішення хешем, не regex-копією.
        marks.add_field(field, text, value)
        return "rows.yml#exact", value
    patterns.add(field, value, exact)
    return exact, value


def _discard_guess(error: str | None) -> bool:
    return bool(error) and error.startswith(_NOT_ITEM_CUE)


def _anchor_from_value(value: str, text: str) -> str | None:
    """Сталий regex із самого value, якщо воно є в рядку як ознака, а не мапінг з опису ринку."""
    raw = value.strip()
    if not raw:
        return None
    parts = [part for part in re.split(r"\s+", raw) if part]
    if not parts:
        return None
    if not any(any(char.isalpha() for char in part) for part in parts) and len(raw) < 4:
        return None
    folded = text.casefold()
    if not all(part.casefold() in folded for part in parts):
        return None
    body = r"\s+".join(escape_literal(part) for part in parts)
    if parts[0][:1].isalnum():
        body = r"\b" + body
    if parts[-1][-1:].isalnum():
        body += r"\b"
    return _first_matching(body, text)


def _first_matching(pattern: str, text: str) -> str | None:
    candidates = [pattern]
    if pattern.endswith(r"\b"):
        candidates.append(pattern[:-2])
    row = pl.Series([text])
    for candidate in candidates:
        try:
            check_pattern(candidate)
        except PatternError:
            continue
        if match_mask(row, candidate)[0]:
            return candidate
    return None


def _fallback(
    partial: object,
    text: str,
    spec: FieldSpec,
    ledger: Ledger,
    cues: Cues,
) -> tuple[str, str] | None:
    """Модель дала значення, але не патерн: сталий якорь з value, не копія рядка."""
    if not isinstance(partial, ExtractAnswer):
        return None
    try:
        value = normalize_value(partial.value, spec)
    except ResponseError:
        return None
    if value == EMPTY_VALUE:
        return literal_pattern(text), value
    if spec.is_measure:
        return None
    anchor = _anchor_from_value(value, text)
    if anchor is None:
        return None
    try:
        return _accept_pattern(anchor, value, text, spec, ledger, cues)
    except ResponseError:
        return None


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


def _attach(frame: pl.DataFrame, catalog: Catalog, ledger: Ledger, spec: FieldSpec) -> pl.DataFrame:
    values = pl.DataFrame({"key": ledger.texts, "value": ledger.values})
    joined = catalog.keys.to_frame().join(values, on="key", how="left", maintain_order="left")
    column = joined.select(
        pl.when(pl.col("value") == EMPTY_VALUE).then(None).otherwise(pl.col("value")).alias(spec.name)
    ).to_series()
    if spec.is_measure:  # у таблиці — число; одиниця в назві колонки (стан із «3 мм» лишається в patterns)
        column = pl.Series(
            measure_column(spec), [measure_number(value) for value in column.to_list()], dtype=pl.Float64
        )
    return frame.drop(spec.name, column.name, strict=False).with_columns(column)


def _stats(
    spec: FieldSpec,
    catalog: Catalog,
    ledger: Ledger,
    patterns: ValuePatterns,
    marks: RowMarks,
    stale: int,
    dropped: tuple[str, ...] = (),
) -> FieldStats:
    settled = ledger.settled
    empty_mask = settled & (ledger.values == EMPTY_VALUE)
    counts = ledger.counts
    return FieldStats(
        name=spec.name,
        filled=int(counts.filter(settled & ~empty_mask).sum() or 0),
        empty=int(counts.filter(empty_mask).sum() or 0),
        undecided=int(counts.filter(~settled).sum() or 0),
        patterns=sum(len(p) for p in patterns.data.get(spec.name, {}).values())
        + sum(len(h) for h in marks.field_marks(spec.name).values()),
        uniques=len(catalog.texts),
        stale=stale,
        dropped=dropped,
    )
