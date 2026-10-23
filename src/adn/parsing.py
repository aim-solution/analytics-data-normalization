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
    Ledger,
    LoopOptions,
    StepCallback,
    StepEvent,
    ask,
    build_catalog,
)
from adn.llm import LLMClient
from adn.prompts import extract_system, verify_prompt, verify_system
from adn.rules import (
    EMPTY_VALUE,
    VALUE_SLOT,
    PatternError,
    RowMarks,
    ValuePatterns,
    canonical_number,
    capture_groups,
    check_pattern,
    clean_pattern,
    escape_literal,
    extract_values,
    fold_confusables,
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
    without_capture,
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
# Ознака закритого значення — сам товар (слово, скорочення, вид), а не число чи чужа характеристика.
_NOT_ITEM_CUE = "pattern має захоплювати ознаку самого товару (слово, скорочення, вид товару), а не "
_CUE_IS_NUMBER = _NOT_ITEM_CUE + "число, кількість чи розмір. Якщо такої ознаки в рядку немає — поверни null."
_CUE_IS_FOREIGN = (
    _NOT_ITEM_CUE + "фрагмент іншої характеристики ({shown}). Якщо такої ознаки в рядку немає — поверни null."
)
_BULKY_PATTERN = (
    "pattern копіює рядок або довший за 80 символів. Залиш лише сталу ознаку цього "
    "значення (слова самого value / еквівалентні написання), без складу й специфікацій, виробника, "
    "кількості та інших характеристик."
)
_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
_LETTERS = re.compile(r"[^\W\d_]{2,}", re.UNICODE)
_QUANTIFIER = re.compile(r"\{[^}]*\}")
_UNIT_POWER = re.compile(r"(?<=[^\W\d_])[23](?!\d)")  # степінь одиниці (м3, m2), не число
_CHARCLASS = re.compile(r"\[[^\]]*\]")
_MEASURE_BAD_NUMBER = (
    "value для measure має містити рівно одне число (як приклад у MEANING). "
    "Кілька чисел або жодного — поверни null."
)
_MEASURE_ONE_GROUP = (
    "pattern для measure: візьми число в ОДНУ групу (…), напр. `(\\d+)\\s*<одиниця>` або `\\d+x\\d+x(\\d+)`; "
    "решта дужок — (?:…). Число з групи стане значенням кожного рядка, де збігся pattern."
)
_MEASURE_NEED_CONTEXT = (
    "pattern для measure має прив'язати число до одиниці, до слова-мітки цієї характеристики або до "
    "сусідніх чисел розміру (напр. `\\d+x\\d+x(\\d+)`), а не брати саме число."
)
_MEASURE_EXTRA_WORDS = (
    "pattern для measure тримає число лише словом (бренд, лінійка, інша характеристика), без одиниці "
    "чи розміру. Прив'яжи число до одиниці або до запису розміру."
)
_MEASURE_SEVERAL = (
    "у рядку кілька різних чисел цієї характеристики біля слів з hint. "
    "Поверни value null — конкретне число не підходить усім."
)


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


def _weak_evidence(matched: str, text: str, foreign: list[tuple[str, str]], evidence: set[str]) -> str | None:
    """Чому збіг не є ознакою закритого значення (None — є).

    Конфіг — бриф, а не межа: ознаку, якої в ньому немає, модель визначає сама. Рушій відкидає лише
    те, що ознакою товару не буває за будовою: збіг без слова (число, кількість, розмір) і збіг, який
    цілком покриває збережений патерн іншої характеристики (бренд, лінійка). Ознака, названа в конфігу,
    приймається завжди."""
    if _evidence_supported(matched, evidence):
        return None
    if not _ANY_LETTER.search(_UNIT_AFTER_NUMBER.sub(" ", matched)):  # «д/с» — ознака, «500 г» — ні
        return _CUE_IS_NUMBER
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
            return _CUE_IS_FOREIGN.format(shown=f"{field}: «{other}»")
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
) -> ParseResult:
    marks = marks if marks is not None else RowMarks(None)
    specs = _select_specs(config, only)
    _check_columns(specs, column)
    scope = include_scope(frame)
    catalog = build_catalog(frame, column, scope, catalog_key=options.catalog_key)
    dropped = {spec.name: _drop_disallowed(spec, patterns, marks) for spec in specs}
    stale = {spec.name: _stale_exact(catalog, patterns, marks, spec.name) for spec in specs}
    no_cue = {spec.name: _no_cue_rows(catalog.texts, spec) for spec in specs}
    # Закриті поля — останніми: їхні ознаки перевіряються на збіги вже знайдених вільних полів
    # (бренд, лінійка), тож від порядку полів у конфігу це не залежить. Колонки — в порядку конфігу.
    for spec in sorted(specs, key=lambda s: s.is_closed):
        _run_field(catalog, config, spec, llm, patterns, options, on_step, marks, no_cue[spec.name])

    out = frame
    stats: list[FieldStats] = []
    for spec in specs:
        rules, field_marks = patterns.rules(spec.name), marks.field_marks(spec.name)
        absent = _learned_absent(catalog.texts, rules, field_marks, no_cue[spec.name])
        final = replay(catalog, rules, field_marks, absent)
        out = _attach(out, catalog, final, spec.name)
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
    clash = [s.name for s in specs if s.name.casefold() in protected]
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
            "запису в ROW (роздільники, кількість цифр, одиниця), щоб він їх не зачіпав."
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
        raise ResponseError("перевірку шаблону на інших рядках не вдалося виконати; спробуй вужчий pattern")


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
) -> None:
    given_up: pl.Series | None = None
    system = extract_system(config, spec)
    verify = _Verifier(llm, config, spec) if spec.is_measure else None
    used = 0

    while True:
        ledger = _replay_field(catalog, patterns, marks, spec.name, given_up, no_cue)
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
            prompt_chars=options.prompt_chars,
            clip_mode=options.clip_mode,
        )
        used += asked.calls + (verify.calls if verify else 0)
        if verify:
            verify.calls = 0
        rule, kind, note = asked.answer, "value", ""
        if rule is None:
            # Значення без ознаки самого товару не зберігаємо: це здогад.
            rule = (
                None
                if _discard_guess(asked.error)
                else _fallback(asked.partial, text, spec, ledger, (evidence, foreign))
            )
            if rule:
                kind, note = "fallback", f"патерн відхилено ({asked.error}); збережено сталу ознаку значення"
            else:
                # Зірвана відповідь — не «ознаки немає»: рядок лишається невирішеним.
                ledger.give_up(idx)
                given_up = ledger.given_up
                _emit(on_step, llm, ledger, spec, "failed", "", None, (0, 0), asked.error or "")
                continue

        kept = _keep_if_unique(catalog, patterns, marks, spec.name, text, idx, rule, given_up)
        if kept is None:
            ledger.give_up(idx)
            given_up = ledger.given_up
            _emit(
                on_step,
                llm,
                ledger,
                spec,
                "failed",
                "",
                None,
                (0, 0),
                "немає однозначного збігу; копію рядка не зберігаємо",
            )
            continue
        pattern, value = kept
        if pattern != rule[0] and value != EMPTY_VALUE:
            note = note or "немає однозначного збігу; загальний патерн відкликано, збережено точний рядок"
        ledger = _replay_field(catalog, patterns, marks, spec.name, given_up, no_cue)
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
    cues: Cues,
    verify: Callable[[Ledger, str, str, str], None] | None = None,
) -> tuple[str, str]:
    value = normalize_value(answer.value, spec)
    if value == EMPTY_VALUE:
        if spec.is_closed and not null_gate[0]:
            null_gate[0] = True
            raise RecheckRequest(_NULL_RECHECK)
        # «Немає значення» не узагальнюється: лише ідентичний (повний) рядок, патерн моделі ігнорується.
        return literal_pattern(text), value
    pattern = clean_pattern(answer.pattern)
    if is_bulky_pattern(pattern):
        if spec.is_measure:
            raise ResponseError(_BULKY_PATTERN)
        anchor = _anchor_from_value(value, text)
        if anchor is None:
            raise ResponseError(_BULKY_PATTERN)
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
) -> tuple[str, str]:
    """Патерн має компілюватись, збігатися з рядком і не переписувати чужі значення.

    Повертає (патерн, значення для patterns.yml): для measure з групою (…) — шаблон «{} мм»."""
    pattern = clean_pattern(pattern)
    try:
        check_pattern(pattern)
    except PatternError as exc:
        raise ResponseError(str(exc)) from exc
    if not match_mask(pl.Series([text]), pattern)[0]:
        folded = fold_confusables(pattern, text)
        if folded is None:
            raise ResponseError("pattern не збігається з наданим рядком (ROW)")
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
            raise ResponseError(weak)
    if not spec.is_closed and has_digits(value) and not is_template(stored):
        mixed = mixed_numbers(ledger.texts, pattern)
        if mixed:
            shown = ", ".join(f"«{m}»" for m in mixed)
            raise ResponseError(
                f"pattern збігається з фрагментами з різними числами ({shown}), тож конкретне "
                f"значення {value!r} не підійде всім. Зафіксуй у pattern конкретне число для цього значення."
            )
    try:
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
    """Слова-мітки виміру: з hint і з назви самого поля (назва поля — теж частина брифу)."""
    text = f"{spec.name} {spec.hint}"
    return {token.casefold() for token in _TOKEN.findall(text) if any(char.isalpha() for char in token)}


def _pattern_numbers(pattern: str) -> list[str]:
    stripped = _QUANTIFIER.sub(" ", pattern)
    stripped = _CHARCLASS.sub(" ", stripped)
    stripped = re.sub(r"\\d", " ", stripped)
    stripped = _UNIT_POWER.sub("", stripped)
    return _numbers(stripped)


def _letter_words(source: str) -> list[str]:
    plain = re.sub(r"\\[A-Za-z]", " ", source)
    plain = re.sub(r"\\.", " ", plain)
    return [word.casefold() for word in _LETTERS.findall(plain)]


def _word_allowed(word: str, hint: set[str]) -> bool:
    if word in hint:
        return True
    if len(word) < 4:
        return any(word in token or token in word for token in hint)
    long = [token for token in hint if len(token) >= 3]
    return any(_related_token(word, token) for token in long)


def _hint_units(spec: FieldSpec) -> set[str]:
    """Одиниці з прикладу в hint: слово поруч із числом («100 мм», «140 кг/м³»), ³/² як 3/2."""
    hint = spec.hint.casefold()
    word = r"([^\W\d][\w/.]*)"
    beside = rf"{_NUMBER.pattern}\s*{word}|{word}\s*{_NUMBER.pattern}"
    units = {(match.group(1) or match.group(2) or "").strip(".") for match in re.finditer(beside, hint)}
    return {_fold_powers(unit) for unit in units if len(unit) >= 2}


def _fold_powers(text: str) -> str:
    return text.replace("³", "3").replace("²", "2")


def _measure_cues(spec: FieldSpec) -> set[str]:
    """Слова, біля яких у рядку стоїть число цієї характеристики: назва поля й одиниці з hint.

    Без прикладу в hint — усі слова hint (ширше, але безпечно)."""
    words = _hint_units(spec) or _hint_words(spec)
    words |= {token.casefold() for token in _TOKEN.findall(spec.name) if not token.isdigit()}
    return {_fold_powers(w) for w in words if len(w) >= 2}


def _unit_after_number(matched: str, number: str, spec: FieldSpec) -> bool:
    """У збігу саме число value стоїть з одиницею з hint — сильна ознака, слово-мітка не важливе."""
    units = _hint_units(spec)
    if not units:
        return False
    alt = "|".join(re.escape(unit) for unit in sorted(units, key=len, reverse=True))
    folded = _fold_powers(matched.casefold())
    return any(
        _norm_number(m.group(1)) == number for m in re.finditer(rf"({_NUMBER.pattern})\s*(?:{alt})", folded)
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
) -> Ledger:
    rules, field_marks = patterns.rules(field), marks.field_marks(field)
    absent = _learned_absent(catalog.texts, rules, field_marks, no_cue)
    return _replay_keeping(catalog, rules, given_up, field_marks, absent)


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
        escape_literal(w) + (r"\w*" if len(w) >= 5 and w.isalpha() else "")
        for w in sorted(words, key=len, reverse=True)
    )
    num = r"\d+(?:[.,]\d+)?"
    near = rf"(?i){num}\s*[-:=]?\s*(?:{alt})|(?:{alt})\s*[-:=]?\s*{num}"
    folded = texts.str.replace_all("³", "3").str.replace_all("²", "2")
    return ~folded.str.contains(near).fill_null(False)


def _adjacent_measure_numbers(text: str, spec: FieldSpec) -> set[str]:
    tokens = [word for word in _hint_words(spec) if len(word) >= 2]
    if not tokens:
        return set()
    alt = "|".join(re.escape(word) for word in sorted(tokens, key=len, reverse=True))
    pair = re.compile(
        rf"(?P<n1>{_NUMBER.pattern})\s*[-:]?\s*(?:{alt})"
        rf"|(?:{alt})\s*[-:]?\s*(?P<n2>{_NUMBER.pattern})",
        re.IGNORECASE,
    )
    found: set[str] = set()
    for match in pair.finditer(text):
        raw = match.group("n1") or match.group("n2")
        if raw:
            found.add(_norm_number(raw))
    return found


def _reject_if_not_measure(pattern: str, value: str, text: str, spec: FieldSpec) -> None:
    number = _value_number(value)
    if number is None:
        raise ResponseError(_MEASURE_BAD_NUMBER)
    hint = _hint_words(spec)
    groups = capture_groups(pattern)
    if groups > 1:
        raise ResponseError(_MEASURE_ONE_GROUP)
    if groups == 1:
        captured = pl.Series([text]).str.extract(full_pattern(pattern), 1)[0]
        if canonical_number(captured) != canonical_number(number):
            raise ResponseError(
                f"група (…) у ROW захоплює «{captured or ''}», а value — {number}. "
                "Група має охоплювати саме число цієї характеристики."
            )
        context = without_capture(pattern)
        has_size = bool(re.search(r"\\d|\d", _QUANTIFIER.sub(" ", context)))
        sized = has_size
        if not has_size and not any(_word_allowed(word, hint) for word in _letter_words(context)):
            raise ResponseError(_MEASURE_NEED_CONTEXT)
    else:
        sized = False
        if re.search(r"\\d", _CHARCLASS.sub(" ", pattern)):
            raise ResponseError(_MEASURE_ONE_GROUP)
        found = _pattern_numbers(pattern)
        if number not in found:
            raise ResponseError(_MEASURE_ONE_GROUP)
        if any(item != number for item in found):
            raise ResponseError(_MEASURE_ONE_GROUP)
        if not any(_word_allowed(word, hint) for word in _letter_words(pattern)):
            raise ResponseError(_MEASURE_ONE_GROUP)
    matched = _matched_text(text, pattern)
    words = [word for word in _letter_words(pattern) + _letter_words(matched) if len(word) >= 4]
    # Слова поза MEANING лише звужують шаблон, якщо число вже прив'язане до розміру чи одиниці;
    # без цього слово-марка («Izovat 105») само стало б ознакою значення.
    extra = any(not _word_allowed(word, hint) for word in words)
    if extra and not sized and not _unit_after_number(matched, number, spec):
        raise ResponseError(_MEASURE_EXTRA_WORDS)
    nearby = _adjacent_measure_numbers(text, spec)
    if len(nearby) > 1:
        raise ResponseError(_MEASURE_SEVERAL)


def _reject_if_clashes(ledger: Ledger, pattern: str, value: str) -> None:
    """Як filter: загальний патерн не може переписати вже вирішені рядки іншим значенням."""
    clash = ledger.clashes(extract_values(ledger.texts, pattern, value))
    if not clash:
        return
    shown = "; ".join(f"«{row}» уже {old} (нове {new})" for row, old, new in clash)
    raise ResponseError(
        f"pattern занадто широкий і збігається з рядками з іншим значенням: {shown}. "
        "Звузь патерн, щоб він їх не зачіпав."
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
