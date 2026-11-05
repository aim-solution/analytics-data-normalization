"""Спільне ядро циклу «візьми рядок → LLM → патерн → застосуй до всіх → повтори».

Економія токенів закладена тут:
* LLM бачить лише унікальні нормалізовані описи (дублікати зникають);
* кожен патерн локально закриває всі схожі рядки, тому викликів ≪ рядків;
* патерни зберігаються після кожного кроку — повторний запуск продовжує, а не починає з нуля.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Generic, TypeVar

import polars as pl
from pydantic import BaseModel
from rapidfuzz import fuzz, process

from adn.llm import LLMClient
from adn.prompts import row_prompt
from adn.schemas import RecheckRequest, ResponseError, is_json_error, parse_answer

MAX_SIMILAR_POOL = 20_000  # скільки незакритих рядків порівнювати при пошуку «схожих»
MAX_PROMPT_CHARS = 4000  # модель бачить рядок повністю; обрізання — лише запобіжник
JSON_RETRIES = 2  # обрізаний JSON не витрачає семантичні retries (customs має retries=1)
RECHECKS = 2  # перепитування (null на закритому полі, конфлікт, охоплення) — окремо від retries


class PickStrategy(StrEnum):
    FIRST = "first"  # перший незакритий рядок файлу (за специфікацією)
    FREQUENT = "frequent"  # найчастіший незакритий опис — більше рядків за виклик


class CatalogKey(StrEnum):
    FULL = "full"  # унікальність — увесь нормалізований опис
    STABLE = "stable"  # той самий товар без обсягу поставки та реєстраційного номера


class ClipMode(StrEnum):
    HEAD = "head"  # початок тексту (короткі описи)
    ENDS = "ends"  # початок і кінець (довгі декларації: шапка + марка в хвості)


@dataclass(frozen=True)
class LoopOptions:
    max_calls: int = 500  # ліміт викликів LLM (разом із повторами) на одне завдання
    # parse: групове research невирішених описів (групування — завжди; пошук — до max_search запитів)
    research: bool = False
    max_search: int = 0  # ліміт пошукових запитів Google на запуск; 0 — без пошуку
    examples: int = 4  # скільки «схожих» незакритих рядків показати моделі
    pick: PickStrategy = PickStrategy.FREQUENT
    retries: int = 2  # повторні спроби після відповіді, що не пройшла валідацію
    prompt_chars: int = MAX_PROMPT_CHARS  # скільки символів опису бачить модель (збіг патерна — повний текст)
    catalog_key: CatalogKey = CatalogKey.FULL
    clip_mode: ClipMode = ClipMode.HEAD


@dataclass(frozen=True)
class StepEvent:
    """Подія для UI: один крок циклу."""

    task: str
    # filter/split: include | exclude | split | fallback | failed;
    # parse: pattern | exact | null | unresolved
    kind: str
    pattern: str
    value: str | None
    uniques: int
    rows: int
    remaining_rows: int
    total_rows: int
    calls: int
    cost: float | None
    note: str = ""
    row: str = ""  # фрагмент рядка, про який крок (рішення лише для нього чи невирішений)


StepCallback = Callable[[StepEvent], None]


# ── Каталог унікальних описів ────────────────────────────────────────────────


# «1.500,6000» → «1500,6000»: крапка розряду всередині числа з комою збила б шаблон на «500,6000».
_DOT_THOUSANDS = r"(\d)\.(\d{3}(?:\.\d{3})*,\d)"


def normalize(texts: pl.Series) -> pl.Series:
    cleaned = texts.cast(pl.String).fill_null("").str.replace_all(r"\s+", " ").str.strip_chars()
    for _ in range(3):  # по одній крапці за прохід: «1.234.567,8»
        cleaned = cleaned.str.replace_all(_DOT_THOUSANDS, "${1}${2}")
    return cleaned


# Обсяг поставки — число з лічильною одиницею — не ознака товару. Одиниці міри (м², м³, кг, л)
# не чіпаємо: для якогось ринку це характеристика товару (площа, об'єм, вага), а не поставка.
_GENERIC_UNITS = (
    r"шт\.?",
    r"піддон\w*",
    r"упак\w*",
    r"pcs\.?",
)


_SHIPMENT_QTY = rf"(?i)\d+(?:[.,]\d+)?\s*(?:{'|'.join(_GENERIC_UNITS)})(?:\b|$)"


# Ключове слово — окреме слово, а номер — сегменти з цифрою через «./:» (необов'язковий
# буквений префікс «В.»): «тумба», «turn», «lotus» лишаються, і наступне слово після
# «ПАРТІЇ: 3808.» теж.
_ID_SEGMENT = r"[\w-]*\d[\w-]*"
_REGISTRY_ID = (
    r"(?i)\b(?:парті[їяіи]\w*|batch|lot|арт(?:икул)?|ту(?:\s+у)?|tu)\b\.?\s*[:№#]?\s*"
    rf"(?:[^\W\d_]{{1,3}}\.\s*)?{_ID_SEGMENT}(?:[./:]{_ID_SEGMENT})*"
)


# «арт. 90202792-1500,60м2»: дефіс перед кількістю з комою — роздільник, не частина номера.
_DASH_BEFORE_DECIMAL = r"(\d)-(\d+,\d+\s*[^\W\d_])"


def stabilize(texts: pl.Series) -> pl.Series:
    """Ключ унікальності без обсягу поставки та реєстраційного номера рядка."""
    return (
        texts.str.replace_all(_SHIPMENT_QTY, " ")
        .str.replace_all(_DASH_BEFORE_DECIMAL, "${1} ${2}")
        .str.replace_all(_REGISTRY_ID, " ")
        .str.replace_all(r"\s+", " ")
        .str.strip_chars()
    )


@dataclass(frozen=True)
class Catalog:
    keys: pl.Series  # по рядку файлу: нормалізований опис ("" — порожній або поза областю)
    texts: pl.Series  # унікальні непорожні описи в порядку першої появи
    counts: pl.Series  # скільки рядків файлу має кожен унікальний опис

    @property
    def total_rows(self) -> int:
        return int(self.counts.sum() or 0)


def build_catalog(
    frame: pl.DataFrame,
    column: str,
    scope: pl.Series | None = None,
    catalog_key: CatalogKey = CatalogKey.FULL,
) -> Catalog:
    keys = normalize(frame[column]).alias("key")
    if catalog_key is CatalogKey.STABLE:
        keys = stabilize(keys).alias("key")
    if scope is not None:
        keys = pl.select(pl.when(scope).then(keys).otherwise(pl.lit(""))).to_series().alias("key")
    uniques = keys.to_frame().filter(pl.col("key") != "").group_by("key", maintain_order=True).len()
    return Catalog(keys=keys, texts=uniques["key"], counts=uniques["len"].cast(pl.Int64))


# ── Стан циклу ───────────────────────────────────────────────────────────────


class Ledger:
    """Що вже вирішено щодо унікальних описів. `values[i]` — рішення; null — ще ні."""

    def __init__(self, catalog: Catalog) -> None:
        n = len(catalog.texts)
        self.catalog = catalog
        self.texts = catalog.texts
        self.counts = catalog.counts
        self.values = pl.Series("value", [None] * n, dtype=pl.String)
        self.settled = pl.Series("settled", [False] * n, dtype=pl.Boolean)
        self.given_up = pl.Series("given_up", [False] * n, dtype=pl.Boolean)
        self.weak = pl.Series("weak", [False] * n, dtype=pl.Boolean)

    # -- запити
    def pending(self) -> pl.Series:
        return ~self.settled & ~self.given_up

    def pending_rows(self) -> int:
        return int(self.counts.filter(self.pending()).sum() or 0)

    def pick(self, strategy: PickStrategy) -> int | None:
        pending = self.pending()
        if not pending.any():
            return None
        if strategy is PickStrategy.FIRST:
            return int(pending.arg_true()[0])
        weights = self.counts.zip_with(pending, pl.Series([-1] * len(self.counts)))
        return int(weights.arg_max())  # type: ignore[arg-type]

    def similar(
        self,
        idx: int,
        limit: int,
        *,
        prompt_chars: int = MAX_PROMPT_CHARS,
        clip_mode: ClipMode = ClipMode.HEAD,
    ) -> list[str]:
        """Незакриті рядки, найбільш схожі на цільовий (контекст, щоб патерн узагальнювався)."""
        if limit <= 0:
            return []
        target = self.texts[idx]
        pool = self.texts.filter(self.pending())
        if len(pool) > MAX_SIMILAR_POOL:
            pool = pool.gather_every(len(pool) // MAX_SIMILAR_POOL + 1)
        hits = process.extract(
            target, pool.to_list(), scorer=fuzz.token_set_ratio, limit=limit + 1, score_cutoff=40
        )
        return [clip(text, prompt_chars, mode=clip_mode) for text, _score, _i in hits if text != target][
            :limit
        ]

    # -- зміни
    def settle(self, hit: pl.Series, value: str, *, overwrite: bool = False) -> tuple[int, int]:
        """Фіксує `value` для рядків `hit` (bool). Повертає (унікальних, рядків) нововирішених."""
        constant = pl.select(pl.when(hit).then(pl.lit(value)).otherwise(None)).to_series()
        return self._apply(hit, constant, overwrite)

    def reopen(self, hit: pl.Series) -> None:
        """Знімає рішення з рядків `hit`: вони знову в черзі."""
        self.values = pl.select(pl.when(hit).then(None).otherwise(self.values)).to_series().alias("value")
        self.settled = (self.settled & ~hit).alias("settled")

    def settle_values(self, values: pl.Series, *, weak: bool = False) -> tuple[int, int]:
        """Фіксує значення з серії (null — немає збігу, не чіпаємо).

        `weak=True` — «слабке» рішення (характеристики немає): будь-яке правило з конкретним
        значенням його перекриває, і воно не рахується суперечністю."""
        return self._apply(values.is_not_null(), values, overwrite=False, weak=weak)

    def clashes(
        self, new_values: pl.Series, pattern: str, limit: int = 2
    ) -> list[tuple[str, str, str]]:
        """Вже вирішені (не слабкі) рядки, яким нове правило дало б ІНШЕ значення — фрагментом
        довкола збігу `pattern`, щоб модель бачила, що саме він зачепив."""
        firm = self.settled & ~self.weak
        mask = (firm & new_values.is_not_null() & (self.values != new_values)).fill_null(False)
        hits = mask.arg_true().head(limit)
        shown = fragments(self.texts.gather(hits), pattern)
        return [(row, self.values[i] or "", new_values[i]) for row, i in zip(shown, hits, strict=True)]

    def give_up(self, idx: int) -> None:
        self.given_up[idx] = True

    def _apply(
        self, hit: pl.Series, values: pl.Series, overwrite: bool, weak: bool = False
    ) -> tuple[int, int]:
        if overwrite:
            writable = hit
        elif weak:
            writable = hit & ~self.settled
        else:
            writable = hit & (~self.settled | self.weak)  # конкретне значення перекриває слабке
        fresh = writable & ~self.settled
        self.values = values.zip_with(writable, self.values).alias("value")
        self.settled = (self.settled | writable).alias("settled")
        self.weak = (
            pl.select(pl.when(writable).then(pl.lit(weak)).otherwise(self.weak)).to_series().alias("weak")
        )
        return int(fresh.sum()), int(self.counts.filter(fresh).sum() or 0)


FRAGMENT_CONTEXT = 60  # символів довкола збігу у прикладах, які показуємо моделі


def fragments(texts: pl.Series, pattern: str) -> list[str]:
    """Шматки рядків довкола збігу патерну, зі словом, яке він зачепив, цілим."""
    words = texts.str.extract(rf"(?i)\w*(?:{pattern.removeprefix('(?i)')})\w*", 0).to_list()
    out = []
    for row, word in zip(texts.to_list(), words, strict=True):
        at = row.lower().find(word.lower()) if word else -1
        if at < 0:
            out.append(clip(row, 2 * FRAGMENT_CONTEXT))
            continue
        start, end = max(0, at - FRAGMENT_CONTEXT), at + len(word) + FRAGMENT_CONTEXT
        out.append(("…" if start else "") + row[start:end] + ("…" if end < len(row) else ""))
    return out


def clip(text: str, limit: int = MAX_PROMPT_CHARS, mode: ClipMode = ClipMode.HEAD) -> str:
    if len(text) <= limit:
        return text
    mark = "…"
    if mode is ClipMode.ENDS and limit > len(mark) + 1:
        usable = limit - len(mark)
        tail = max(usable // 2, 1)
        head = usable - tail
        if head >= 1:
            return text[:head] + mark + text[-tail:]
    return text[: limit - 1] + mark


# ── Виклик LLM з валідацією ──────────────────────────────────────────────────


T = TypeVar("T")


@dataclass
class Asked(Generic[T]):
    answer: T | None  # пройшла всі перевірки
    partial: BaseModel | None  # розібрана за схемою, але відхилена перевіркою
    error: str | None
    calls: int = 0  # скільки generate зроблено в цій спробі (ліміт max_calls на поле, не на файл)
    # Відхилені відповіді по черзі: (розібрана відповідь або None, причина для аналітика).
    rejected: list[tuple[BaseModel | None, str]] = field(default_factory=list)


def ask(
    llm: LLMClient,
    *,
    system: str,
    text: str,
    similar: list[str],
    schema: type[BaseModel],
    validate: Callable[[Any], T],
    retries: int,
    known_values: Sequence[str] = (),
    prompt_chars: int = MAX_PROMPT_CHARS,
    clip_mode: ClipMode = ClipMode.HEAD,
    max_output_tokens: int | None = None,
) -> Asked[T]:
    """Питає модель; відповідь, що не пройшла валідацію, повертається їй з поясненням помилки.

    Обрізаний JSON і прохання перепитати (RecheckRequest) — окремі лічильники: це не хибний
    патерн, тож вони не з'їдають семантичні retries (customs має retries=1).
    """
    feedback: str | None = None
    second_look = False  # фідбек — прохання перепитати (RecheckRequest), а не відмова
    partial: BaseModel | None = None
    rejected: list[tuple[BaseModel | None, str]] = []
    calls = 0
    remaining = retries + 1
    extra_json = JSON_RETRIES
    extra_recheck = RECHECKS
    while remaining > 0:
        prompt = row_prompt(
            clip(text, prompt_chars, mode=clip_mode),
            similar,
            feedback,
            known_values=known_values,
            second_look=second_look,
        )
        raw = llm.generate(system=system, prompt=prompt, schema=schema, max_output_tokens=max_output_tokens)
        calls += 1
        try:
            parsed = parse_answer(schema, raw)
        except ResponseError as exc:
            feedback, second_look = str(exc), False
            rejected.append((None, exc.reason))
            if is_json_error(feedback) and extra_json > 0:
                extra_json -= 1
                continue
            remaining -= 1
            continue
        try:
            return Asked(answer=validate(parsed), partial=parsed, error=None, calls=calls, rejected=rejected)
        except RecheckRequest as exc:
            partial = parsed
            feedback, second_look = str(exc), True
            rejected.append((parsed, exc.reason))
            if extra_recheck > 0:
                extra_recheck -= 1
                continue
            remaining -= 1
        except ResponseError as exc:
            partial = parsed
            feedback, second_look = str(exc), False
            rejected.append((parsed, exc.reason))
            remaining -= 1
    return Asked(answer=None, partial=partial, error=feedback, calls=calls, rejected=rejected)
