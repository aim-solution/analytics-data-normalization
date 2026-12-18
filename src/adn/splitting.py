"""`split`: рядок декларації з кількома товарами → окремий запис на кожен товар ринку.

Модель повертає не копії товарів, а маркери їх початку (дослівно з рядка); товари ріжуться
за позиціями маркерів локально. Числові колонки рядка (вага, вартість) діляться між товарами
пропорційно кількості кожного в одній спільній одиниці: яку саме — вирішує модель, рушій одиниць
не тлумачить. Товари поза ринком не стають записами, і їхня частка не переходить на інші.
Відповіді кешуються в splits.yml за хешем опису: повторний запуск — без LLM.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import polars as pl

from adn.config import INCLUDE_COLUMN, ITEM_TEXT_COLUMN, SPLIT_COLUMNS, MarketConfig
from adn.engine import (
    ClipMode,
    LoopOptions,
    StepCallback,
    StepEvent,
    ask,
    clip,
    normalize,
)
from adn.llm import LLMClient
from adn.parsing import include_scope
from adn.prompts import split_system
from adn.rules import PatternError, _atomic_write, _read_yaml, row_key
from adn.schemas import RecheckRequest, ResponseError, SplitAnswer, SplitItem

TASK = "split"
SPLIT_PROMPT_CHARS = 6000  # декларацію не обрізаємо: маркери шукаються в повному тексті
SPLIT_OUTPUT_TOKENS = 2048  # JSON усіх товарів рядка (роздуми — понад це)
MIN_START_CHARS = 8

_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
# Розряди можуть бути розділені пробілом («1 875,75»), зокрема нерозривним.
_GROUPED_NUMBER = re.compile(r"\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d+)?")
# Або крапкою з комою в десяткових («1.500,6000»).
_DOT_GROUPED_NUMBER = re.compile(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?")
_DIGIT_GROUP = re.compile(r"[ \u00a0\u202f]")
_SPACES = re.compile(r"\s+")


class SplitStatus(StrEnum):
    SINGLE = "single"  # один товар — рядок як є
    SPLIT = "split"  # кілька товарів — запис на кожен товар ринку
    FAILED = "failed"  # модель не дала придатної відповіді — рядок цілий, повториться наступного разу
    NO_TARGET = "no_target"  # жодного товару ринку — include = false


@dataclass(frozen=True)
class Piece:
    text: str  # шапка + товар + хвіст (що бачить parse)
    share: float  # частка числових колонок рядка
    quantity: float | None = None  # кількість товару з опису і її одиниця (нормалізована)
    unit: str | None = None


@dataclass(frozen=True)
class SplitStats:
    rows: int  # рядків у файлі
    scope: int  # рядків у області (include = true)
    candidates: int  # рядків із кількістю в тексті (до моделі)
    split: int
    single: int
    failed: int
    no_target: int
    items: int  # записів-товарів після розбиття (у межах області)
    amount_column: str | None  # колонка для перевірки розподілу
    amount_before: float  # сума в області до розбиття
    amount_after: float  # сума після (менше — частка товарів поза ринком)


@dataclass(frozen=True)
class SplitResult:
    frame: pl.DataFrame
    stats: SplitStats


class SplitCache:
    """splits.yml: хеш опису → перевірена відповідь моделі (маркери товарів)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, dict] = {}

    def load(self) -> SplitCache:
        raw = _read_yaml(self.path)
        if raw is None:
            self.data = {}
        elif isinstance(raw, dict):
            self.data = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        else:
            raise PatternError(f"{self.path}: очікується словник «хеш опису → товари»")
        return self

    def get(self, text: str) -> SplitAnswer | None:
        entry = self.data.get(row_key(text))
        if entry is None:
            return None
        try:
            return SplitAnswer.model_validate({k: v for k, v in entry.items() if k != "preview"})
        except ValueError as exc:
            raise PatternError(f"{self.path}: запис {row_key(text)} некоректний — {exc}") from exc

    def put(self, text: str, answer: SplitAnswer) -> None:
        self.data[row_key(text)] = {"preview": clip(text, 120), **answer.model_dump(exclude_none=True)}
        _atomic_write(self.path, self.data)

    def clear(self) -> None:
        self.data = {}
        _atomic_write(self.path, self.data)


# Кількість — число з одиницею або лічильним словом після нього, якою б вона не була: м3, кг, л,
# шт, «рулонів» (рушій одиниць не знає й не тлумачить). Не кількість: число всередині розміру
# («1200х600х50мм»), роздільник розміру («57х3») і величина «на одиницю» («35 кг/м3»).
_AMOUNT = re.compile(r"(?<![xх×*\d.,])\d+(?:[.,]\d+)?\s*([^\W\d_]+)([23³²]?)(\s*/)?", re.IGNORECASE)
_SIZE_SEPARATORS = {"x", "х", "×"}


def is_candidate(text: str, *, all_quantities: bool = False) -> bool:
    """Чи йде рядок у модель: щонайменше дві кількості в одній одиниці — можливо, кілька товарів.

    Один товар зазвичай має по одній кількості в кількох одиницях («76 м3 — 1056 шт»); кілька
    товарів — кілька кількостей ОДНІЄЇ одиниці («28,8 м.кв; 316,8 м.кв»).
    `all_quantities` — і рядок з однією кількістю: модель назве кількість і одиницю товару
    (item_quantity, item_unit). Це приблизно вдвічі більше викликів, тож лише на вимогу."""
    units: Counter[str] = Counter()
    for word, power, per in _AMOUNT.findall(text):
        unit = word.casefold()
        if per or unit in _SIZE_SEPARATORS:
            continue
        if all_quantities:
            return True
        units[(unit + power.replace("³", "3").replace("²", "2"))[:4]] += 1
    return any(count >= 2 for count in units.values())


# ── Розрізання за маркерами ──────────────────────────────────────────────────


def _squash(text: str) -> str:
    return _SPACES.sub(" ", text).strip()


def _find(text: str, marker: str, start: int) -> int:
    """Позиція маркера після `start`: спершу дослівно, потім без урахування регістру."""
    found = text.find(marker, start)
    if found >= 0:
        return found
    lowered = text.lower()
    if len(lowered) != len(text):
        return -1
    return lowered.find(marker.lower(), start)


def _has_number(span: str, number: float) -> bool:
    candidates = [
        *(_DIGIT_GROUP.sub("", raw).replace(",", ".") for raw in _NUMBER.findall(span)),
        *(_DIGIT_GROUP.sub("", raw).replace(",", ".") for raw in _GROUPED_NUMBER.findall(span)),
        *(raw.replace(".", "").replace(",", ".") for raw in _DOT_GROUPED_NUMBER.findall(span)),
    ]
    for raw in candidates:
        value = float(raw)
        if abs(value - number) <= 1e-6 * max(1.0, abs(number)):
            return True
    return False


def cut(text: str, answer: SplitAnswer) -> tuple[str, list[str], str]:
    """(шапка, тексти товарів, хвіст). Непридатна відповідь — ResponseError з поясненням."""
    if not answer.items:
        raise ResponseError("items порожній: у рядку є щонайменше один товар")
    starts: list[int] = []
    pos = 0
    for item in answer.items:
        marker = _squash(item.start)
        if len(marker) < MIN_START_CHARS:
            raise ResponseError(
                f"start {marker!r} закороткий: потрібно щонайменше {MIN_START_CHARS} символів"
            )
        found = _find(text, marker, pos)
        if found < 0:
            raise ResponseError(
                f"start {marker!r} не знайдено в ROW після попереднього товару. Копіюй дослівно і в "
                "порядку тексту; для однакових назв додай розміри."
            )
        starts.append(found)
        pos = found + len(marker)
    end = len(text)
    if answer.footer_start:
        marker = _squash(answer.footer_start)
        found = _find(text, marker, pos)
        if found < 0:
            raise ResponseError(f"footer_start {marker!r} не знайдено в ROW після останнього товару")
        end = found
    bounds = [*starts, end]
    spans = [text[bounds[i] : bounds[i + 1]].strip(" ;,.") for i in range(len(starts))]
    for item, span in zip(answer.items, spans, strict=True):
        _check_numbers(item, span)
    return text[: starts[0]].strip(), spans, text[end:].strip()


def _check_numbers(item: SplitItem, span: str) -> None:
    shown = clip(span, 80)
    if item.quantity is not None and not _has_number(span, item.quantity):
        raise ResponseError(f"quantity {item.quantity:g} немає в тексті товару «{shown}»: бери число з нього")


def shares(items: list[SplitItem]) -> list[float]:
    """Частки всіх товарів рядка (разом 1): за кількістю в спільній одиниці, інакше порівну."""
    if (
        all(i.quantity is not None and i.unit is not None and i.unit == items[0].unit for i in items)
        and sum(i.quantity or 0 for i in items) > 0
    ):
        weights = [float(i.quantity or 0) for i in items]
    else:
        weights = [1.0] * len(items)
    total = sum(weights)
    return [w / total for w in weights]


def pieces(text: str, answer: SplitAnswer) -> list[Piece]:
    """Записи-товари ринку (target) з частками; товари поза ринком лише займають свою частку.

    Один товар у рядку — текст лишається цілим: різати нічого, а той самий опис зберігає свої
    вже вирішені правила й групи research."""
    header, spans, footer = cut(text, answer)
    if len(answer.items) == 1:
        spans, header, footer = [text], "", ""
    result = []
    for item, span, share in zip(answer.items, spans, shares(answer.items), strict=True):
        if item.target:
            result.append(
                Piece(
                    text=" ".join(p for p in (header, span, footer) if p),
                    share=share,
                    quantity=item.quantity,
                    unit=item.unit,
                )
            )
    return result


_SUM_TOLERANCE = 0.001  # відносна похибка суми кількостей (округлення в декларації)
_WHY_TOTAL = "кількість одного товару дорівнює сумі інших — можливо, це підсумок, а не товар"


def total_item(items: list[SplitItem]) -> SplitItem | None:
    """Товар, чия кількість дорівнює сумі кількостей щонайменше двох інших у тій самій одиниці.

    Арифметика, не знання про ринок: така «кількість» зазвичай — загальна сума рядка, записана перед
    переліком товарів. Тоді вона потрапила б у записи двічі (і забрала б собі половину ваги рядка)."""
    for item in items:
        if item.quantity is None or not item.unit:
            continue
        unit = item.unit.casefold()
        others = [
            o.quantity for o in items if o is not item and o.quantity and (o.unit or "").casefold() == unit
        ]
        if len(others) >= 2 and abs(sum(others) - item.quantity) <= _SUM_TOLERANCE * item.quantity:
            return item
    return None


def _validate(answer: SplitAnswer, text: str, warned: set[str]) -> SplitAnswer:
    cut(text, answer)
    total = total_item(answer.items)
    if total is not None and text not in warned:
        # Один раз: модель може наполягти (тоді це справді окремий товар) — рішення за нею.
        warned.add(text)
        raise RecheckRequest(
            f"Кількість товару «{total.start}» ({total.quantity:g} {total.unit}) дорівнює сумі кількостей "
            "інших товарів рядка в тій самій одиниці. Схоже, це загальна кількість, записана перед "
            "переліком, а не окремий товар: тоді не включай її в items (ці слова належать шапці). "
            "Якщо це справді окремий товар — поверни ту саму відповідь.",
            _WHY_TOTAL,
        )
    return answer


# ── Прогін ───────────────────────────────────────────────────────────────────


def split_rows(
    frame: pl.DataFrame,
    column: str,
    config: MarketConfig,
    llm: LLMClient,
    cache: SplitCache,
    options: LoopOptions,
    amount_columns: tuple[str, ...] = (),
    on_step: StepCallback | None = None,
    *,
    all_quantities: bool = False,
) -> SplitResult:
    if ITEM_TEXT_COLUMN in frame.columns:
        raise ValueError(
            f"Файл уже розбито (є колонка '{ITEM_TEXT_COLUMN}'). Запускайте split на результаті filter."
        )
    clash = [c for c in SPLIT_COLUMNS if c in frame.columns]
    if clash:
        raise ValueError(f"Колонки {', '.join(clash)} службові для split — перейменуйте їх у файлі.")
    scope = include_scope(frame)
    texts = normalize(frame[column])
    in_scope = scope if scope is not None else pl.Series([True] * frame.height)

    candidate = [
        bool(s) and bool(t) and is_candidate(t, all_quantities=all_quantities)
        for s, t in zip(in_scope, texts, strict=True)
    ]
    counts: dict[str, int] = {}
    for t, c in zip(texts, candidate, strict=True):
        if c:
            counts[t] = counts.get(t, 0) + 1
    pending = sorted((t for t in counts if cache.get(t) is None), key=lambda t: -counts[t])

    system = split_system(config)
    warned: set[str] = set()  # рядки, де модель уже бачила зауваження про підсумок
    used = 0
    remaining_rows = sum(counts[t] for t in pending)
    total_rows = sum(counts.values())
    for text in pending:
        if used >= options.max_calls:
            break
        asked = ask(
            llm,
            system=system,
            text=text,
            similar=[],
            schema=SplitAnswer,
            validate=lambda a, t=text: _validate(a, t, warned),
            retries=options.retries,
            prompt_chars=SPLIT_PROMPT_CHARS,
            clip_mode=ClipMode.HEAD,
            max_output_tokens=SPLIT_OUTPUT_TOKENS,
        )
        used += asked.calls
        remaining_rows -= counts[text]
        if asked.answer is not None:
            cache.put(text, asked.answer)
            targets = sum(item.target for item in asked.answer.items)
            label = f"{targets}/{len(asked.answer.items)} товарів ринку"
            _emit(on_step, llm, "split", label, counts[text], remaining_rows, total_rows, "")
        else:
            _emit(on_step, llm, "failed", "", 0, remaining_rows, total_rows, asked.error or "")

    return _build(frame, texts, in_scope, candidate, cache, amount_columns)


def _build(
    frame: pl.DataFrame,
    texts: pl.Series,
    in_scope: pl.Series,
    candidate: list[bool],
    cache: SplitCache,
    amount_columns: tuple[str, ...],
) -> SplitResult:
    rows: list[int] = []
    item_no: list[int] = []
    item_count: list[int] = []
    item_share: list[float] = []
    item_quantity: list[float | None] = []
    item_unit: list[str | None] = []
    item_text: list[str | None] = []
    status: list[str | None] = []
    excluded: list[int] = []  # позиції у виході, де include стає false (no_target)
    tally = {s: 0 for s in SplitStatus}

    def emit(
        row: int,
        no: int,
        count: int,
        share: float,
        text: str | None,
        st: SplitStatus | None,
        quantity: float | None = None,
        unit: str | None = None,
    ) -> None:
        rows.append(row)
        item_no.append(no)
        item_count.append(count)
        item_share.append(share)
        item_quantity.append(quantity)
        item_unit.append(unit)
        item_text.append(text)
        status.append(st.value if st else None)

    for row, (text, scoped, is_cand) in enumerate(zip(texts, in_scope, candidate, strict=True)):
        if not scoped:
            emit(row, 1, 1, 1.0, text or None, None)
            continue
        answer = cache.get(text) if is_cand else None
        if not is_cand:
            tally[SplitStatus.SINGLE] += 1
            emit(row, 1, 1, 1.0, text, SplitStatus.SINGLE)
        elif answer is None:
            tally[SplitStatus.FAILED] += 1
            emit(row, 1, 1, 1.0, text, SplitStatus.FAILED)
        else:
            found = pieces(text, answer)
            if not found:
                tally[SplitStatus.NO_TARGET] += 1
                excluded.append(len(rows))
                emit(row, 1, 1, 1.0, text, SplitStatus.NO_TARGET)
                continue
            st = SplitStatus.SPLIT if len(answer.items) > 1 else SplitStatus.SINGLE
            tally[st] += 1
            for no, piece in enumerate(found, start=1):
                emit(row, no, len(found), piece.share, piece.text, st, piece.quantity, piece.unit)

    out = frame[rows].with_columns(
        pl.Series("source_row", [r + 1 for r in rows], dtype=pl.Int64),
        pl.Series("item_no", item_no, dtype=pl.Int64),
        pl.Series("item_count", item_count, dtype=pl.Int64),
        pl.Series("item_share", item_share, dtype=pl.Float64),
        pl.Series("item_quantity", item_quantity, dtype=pl.Float64),
        pl.Series("item_unit", item_unit, dtype=pl.String),
        pl.Series(ITEM_TEXT_COLUMN, item_text, dtype=pl.String),
        pl.Series("split_status", status, dtype=pl.String),
    )
    numeric = [c for c in amount_columns if c in frame.columns and frame[c].dtype.is_numeric()]
    if numeric:
        out = out.with_columns((pl.col(c).cast(pl.Float64) * pl.col("item_share")).alias(c) for c in numeric)
    if excluded and INCLUDE_COLUMN in out.columns:
        mask = pl.Series([False] * out.height)
        mask[excluded] = True
        out = out.with_columns(
            pl.when(mask).then(pl.lit(False)).otherwise(pl.col(INCLUDE_COLUMN)).alias(INCLUDE_COLUMN)
        )

    amount = numeric[0] if numeric else None
    # записи-товари ринку: в області filter і не no_target
    scope_out = pl.Series(
        [bool(in_scope[r]) and st != SplitStatus.NO_TARGET for r, st in zip(rows, status, strict=True)]
    )
    stats = SplitStats(
        rows=frame.height,
        scope=int(in_scope.sum()),
        candidates=sum(candidate),
        split=tally[SplitStatus.SPLIT],
        single=tally[SplitStatus.SINGLE],
        failed=tally[SplitStatus.FAILED],
        no_target=tally[SplitStatus.NO_TARGET],
        items=int(scope_out.sum()),
        amount_column=amount,
        amount_before=float(frame[amount].filter(in_scope).fill_null(0).sum()) if amount else 0.0,
        amount_after=float(out[amount].filter(scope_out).fill_null(0).sum()) if amount else 0.0,
    )
    return SplitResult(frame=out, stats=stats)


def _emit(
    on_step: StepCallback | None,
    llm: LLMClient,
    kind: str,
    label: str,
    rows: int,
    remaining_rows: int,
    total_rows: int,
    note: str,
) -> None:
    if on_step is None:
        return
    on_step(
        StepEvent(
            task=TASK,
            kind=kind,
            pattern=label,
            value=None,
            uniques=1 if rows else 0,
            rows=rows,
            remaining_rows=remaining_rows,
            total_rows=total_rows,
            calls=llm.usage.calls,
            cost=llm.cost(),
            note=note,
        )
    )
