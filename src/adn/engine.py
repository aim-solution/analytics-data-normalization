"""Спільне ядро циклу «візьми рядок → LLM → патерн → застосуй до всіх → повтори».

Економія токенів закладена тут:
* LLM бачить лише унікальні нормалізовані описи (дублікати зникають);
* кожен патерн локально закриває всі схожі рядки, тому викликів ≪ рядків;
* патерни зберігаються після кожного кроку — повторний запуск продовжує, а не починає з нуля.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Generic, TypeVar

import polars as pl
from pydantic import BaseModel
from rapidfuzz import fuzz, process

from adn.llm import LLMClient
from adn.prompts import row_prompt
from adn.schemas import ResponseError, parse_answer

MAX_SIMILAR_POOL = 20_000  # скільки незакритих рядків порівнювати при пошуку «схожих»
MAX_PROMPT_CHARS = 500


class PickStrategy(StrEnum):
    FIRST = "first"  # перший незакритий рядок файлу (за специфікацією)
    FREQUENT = "frequent"  # найчастіший незакритий опис — більше рядків за виклик


@dataclass(frozen=True)
class LoopOptions:
    max_calls: int = 500  # ліміт викликів LLM (разом із повторами) на одне завдання
    examples: int = 4  # скільки «схожих» незакритих рядків показати моделі
    pick: PickStrategy = PickStrategy.FREQUENT
    retries: int = 2  # повторні спроби після відповіді, що не пройшла валідацію


@dataclass(frozen=True)
class StepEvent:
    """Подія для UI: один крок циклу."""

    task: str
    kind: str  # include | exclude | value | fallback | failed
    pattern: str
    value: str | None
    uniques: int
    rows: int
    remaining_rows: int
    total_rows: int
    calls: int
    cost: float
    note: str = ""


StepCallback = Callable[[StepEvent], None]


# ── Каталог унікальних описів ────────────────────────────────────────────────


def normalize(texts: pl.Series) -> pl.Series:
    return texts.cast(pl.String).fill_null("").str.replace_all(r"\s+", " ").str.strip_chars()


@dataclass(frozen=True)
class Catalog:
    keys: pl.Series  # по рядку файлу: нормалізований опис ("" — порожній або поза областю)
    texts: pl.Series  # унікальні непорожні описи в порядку першої появи
    counts: pl.Series  # скільки рядків файлу має кожен унікальний опис

    @property
    def total_rows(self) -> int:
        return int(self.counts.sum() or 0)


def build_catalog(frame: pl.DataFrame, column: str, scope: pl.Series | None = None) -> Catalog:
    keys = normalize(frame[column]).alias("key")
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

    def similar(self, idx: int, limit: int) -> list[str]:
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
        return [clip(text) for text, _score, _i in hits if text != target][:limit]

    # -- зміни
    def settle(self, hit: pl.Series, value: str, *, overwrite: bool = False) -> tuple[int, int]:
        """Фіксує `value` для рядків `hit` (bool). Повертає (унікальних, рядків) нововирішених."""
        constant = pl.select(pl.when(hit).then(pl.lit(value)).otherwise(None)).to_series()
        return self._apply(hit, constant, overwrite)

    def settle_values(self, values: pl.Series, *, weak: bool = False) -> tuple[int, int]:
        """Фіксує значення з серії (null — немає збігу, не чіпаємо).

        `weak=True` — «слабке» рішення (характеристики немає): будь-яке правило з конкретним
        значенням його перекриває, і воно не рахується суперечністю."""
        return self._apply(values.is_not_null(), values, overwrite=False, weak=weak)

    def clashes(self, new_values: pl.Series, limit: int = 2) -> list[tuple[str, str, str]]:
        """Вже вирішені (не слабкі) рядки, яким нове правило дало б ІНШЕ значення."""
        firm = self.settled & ~self.weak
        mask = (firm & new_values.is_not_null() & (self.values != new_values)).fill_null(False)
        hits = mask.arg_true().head(limit).to_list()
        return [(clip(self.texts[i], 150), self.values[i] or "", new_values[i]) for i in hits]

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
        self.weak = pl.select(
            pl.when(writable).then(pl.lit(weak)).otherwise(self.weak)
        ).to_series().alias("weak")
        return int(fresh.sum()), int(self.counts.filter(fresh).sum() or 0)


def clip(text: str, limit: int = MAX_PROMPT_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ── Виклик LLM з валідацією ──────────────────────────────────────────────────


T = TypeVar("T")


@dataclass
class Asked(Generic[T]):
    answer: T | None  # пройшла всі перевірки
    partial: BaseModel | None  # розібрана за схемою, але відхилена перевіркою
    error: str | None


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
) -> Asked[T]:
    """Питає модель; відповідь, що не пройшла валідацію, повертається їй з поясненням помилки."""
    feedback: str | None = None
    partial: BaseModel | None = None
    for _ in range(retries + 1):
        prompt = row_prompt(clip(text), similar, feedback, known_values=known_values)
        raw = llm.generate(system=system, prompt=prompt, schema=schema)
        try:
            parsed = parse_answer(schema, raw)
            partial = parsed
            return Asked(answer=validate(parsed), partial=partial, error=None)
        except ResponseError as exc:
            feedback = str(exc)
    return Asked(answer=None, partial=partial, error=feedback)
