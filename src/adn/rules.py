"""Патерни: перевірка, застосування (Polars/Rust regex) і збереження у YAML.

Єдиний рушій регулярних виразів — Rust `regex` у Polars: лінійний час (без ReDoS),
Unicode, без lookaround і backreferences. Усі патерни застосовуються без урахування регістру.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

import polars as pl
import yaml

CASE_INSENSITIVE = "(?i)"
# Значення без характеристики. Ключ у patterns.yml для «значення немає».
EMPTY_VALUE = ""
# Довший патерн майже завжди копія рядка (митна декларація), а не ознака значення.
MAX_PATTERN_CHARS = 80
BULKY_PATTERN_MESSAGE = (
    "pattern копіює рядок або довший за 80 символів. Залиш лише сталу ознаку "
    "(слова самого рішення / еквівалентні написання), без складу й специфікацій, виробника, "
    "кількості та інших характеристик."
)

_LEADING_CI_FLAG = re.compile(r"^(?:\(\?i\))+")
_HAS_DIGIT = re.compile(r"\d")
_REGEX_META = re.compile(r"([\\.+*?()|\[\]{}^$#&~-])")


class PatternError(ValueError):
    """Патерн некоректний або непридатний для застосування."""


def clean_pattern(pattern: str) -> str:
    """Прибирає зайві пробіли та дубльований прапорець (?i) на початку."""
    return _LEADING_CI_FLAG.sub("", pattern.strip())


def full_pattern(pattern: str) -> str:
    return CASE_INSENSITIVE + clean_pattern(pattern)


def escape_literal(text: str) -> str:
    """Екранує текст як літерал Rust regex (той самий набір метасимволів, що в Polars)."""
    return _REGEX_META.sub(r"\\\1", text)


def pattern_body(pattern: str) -> str:
    """Тіло патерна без зовнішніх ^…$ (для оцінки, чи це копія рядка)."""
    body = clean_pattern(pattern)
    if body.startswith("^"):
        body = body[1:]
    if body.endswith("$") and not body.endswith(r"\$"):
        body = body[:-1]
    return body


def is_bulky_pattern(pattern: str) -> bool:
    """Патерн занадто довгий, щоб бути ознакою значення — типово копія всього опису."""
    return len(pattern_body(pattern)) > MAX_PATTERN_CHARS


def literal_pattern(text: str) -> str:
    """Патерн повного точного збігу з рядком (лише короткі рядки або підтверджена відсутність)."""
    return "^" + escape_literal(text) + "$"


def check_pattern(pattern: str) -> None:
    """Патерн має компілюватись у Rust regex і не збігатися з порожнім текстом."""
    cleaned = clean_pattern(pattern)
    if not cleaned:
        raise PatternError("патерн порожній")
    try:
        matches_empty = bool(pl.Series([""]).str.contains(full_pattern(cleaned))[0])
    except pl.exceptions.PolarsError as exc:
        reason = str(exc).strip().splitlines()[-1] if str(exc).strip() else "помилка синтаксису"
        raise PatternError(f"некоректний regex (Rust-синтаксис, без lookaround): {reason}") from exc
    if matches_empty:
        raise PatternError("патерн збігається з порожнім текстом — він занадто широкий")


def match_mask(texts: pl.Series, pattern: str) -> pl.Series:
    return texts.str.contains(full_pattern(pattern)).fill_null(False)


# Шаблон значення: `{}` замінюється числом, яке захоплює єдина група `(…)` патерна
# («{} mm» + `(\d+)x\d+x\d+\s*mm`). Один патерн закриває всі рядки з такою ознакою.
VALUE_SLOT = "{}"
_NUMBER_TEXT = re.compile(r"^(?:\d+(?:[.,]\d+)?|[.,]\d+)$")  # «.75mm» — теж число


def is_template(value: str) -> bool:
    return VALUE_SLOT in value


def canonical_number(raw: str | None) -> str | None:
    """«050» → «50», «7,50» → «7.5», «.75» → «0.75»: одне число в одному написанні; не число — None."""
    if raw is None or not _NUMBER_TEXT.match(raw.strip()):
        return None
    whole, _, fraction = raw.strip().replace(",", ".").partition(".")
    whole = whole.lstrip("0") or "0"
    fraction = fraction.rstrip("0")
    return f"{whole}.{fraction}" if fraction else whole


def _capturing_opens(pattern: str) -> list[int]:
    """Позиції `(` груп, що захоплюють текст (`(…)`, `(?P<x>…)`), без `(?:…)` і класів `[…]`."""
    opens: list[int] = []
    i, in_class = 0, False
    while i < len(pattern):
        char = pattern[i]
        if char == "\\":
            i += 2
            continue
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
            if pattern[i + 1 : i + 2] == "^":
                i += 1
            if pattern[i + 1 : i + 2] == "]":
                i += 1
        elif char == "(":
            rest = pattern[i + 1 : i + 4]
            if not rest.startswith("?") or (rest.startswith(("?P<", "?<")) and rest[2:3] not in ("=", "!")):
                opens.append(i)
        i += 1
    return opens


def capture_groups(pattern: str) -> int:
    return len(_capturing_opens(pattern))


def _capture_span(pattern: str) -> tuple[int, int] | None:
    """Межі першої групи, що захоплює: від `(` до парної `)` включно."""
    opens = _capturing_opens(pattern)
    if not opens:
        return None
    start = opens[0]
    depth, i, in_class = 0, start, False
    while i < len(pattern):
        char = pattern[i]
        if char == "\\":
            i += 2
            continue
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return start, i + 1
        i += 1
    return None


def without_capture(pattern: str) -> str:
    """Патерн без першої групи, що захоплює: контекст навколо числа."""
    span = _capture_span(pattern)
    if span is None:
        return pattern
    return pattern[: span[0]] + " " + pattern[span[1] :]


_OPEN_DIGITS = re.compile(r"(?<!\\)\\d(?:[+*]|\{\d*,\d*\})")


def narrow_digits(pattern: str, text: str) -> str | None:
    """Відкриті `\\d+` навколо групи → стільки цифр, скільки їх у цьому місці рядка.

    `\\d+x\\d+x(\\d+)` на «1000x600x50» → `\\d{4}x\\d{3}x(\\d+)`: шаблон лишається загальним
    для свого запису розміру, але не бере довжину в записі «50x550x1200». None — нічого звужувати."""
    span = _capture_span(pattern)
    if span is None:
        return None
    tokens = [m for m in _OPEN_DIGITS.finditer(pattern) if not span[0] <= m.start() < span[1]]
    if not tokens:
        return None
    probe, last = [], 0
    for i, m in enumerate(tokens):
        head = pattern[last : m.start()]
        if last <= span[0] < m.start():
            head = head[: span[0] - last] + "(?:" + head[span[0] - last + 1 :]
        probe.append(f"{head}(?P<_d{i}>{m.group(0)})")
        last = m.end()
    tail = pattern[last:]
    if last <= span[0]:
        tail = tail[: span[0] - last] + "(?:" + tail[span[0] - last + 1 :]
    try:
        found = re.search("".join(probe) + tail, text, re.IGNORECASE)
    except re.error:
        return None
    if found is None:
        return None
    # Іменовані групи: інші групи патерна не зсувають нумерацію. `\d+` у гілці, що не
    # збіглася (необов'язкова частина, інша альтернатива), лишається як є.
    narrowed, last = [], 0
    for i, m in enumerate(tokens):
        digits = found.group(f"_d{i}")
        width = m.group(0) if digits is None else rf"\d{{{len(digits)}}}"
        narrowed.append(pattern[last : m.start()] + width)
        last = m.end()
    return "".join(narrowed) + pattern[last:]


# Латиниця й кирилиця, що виглядають однаково: модель часто пише `x` там, де в описі «х».
_TWINS = ("aа", "cс", "eе", "hн", "iі", "kк", "mм", "oо", "pр", "tт", "xх", "yу")
_CONFUSABLE = {a: b for pair in _TWINS for a, b in (pair, pair[::-1])}
_TO_LATIN = {cyrillic: latin for latin, cyrillic in _TWINS}


def fold_twins(text: str) -> str:
    """Одне написання для порівняння: регістр і кирилиця-двійник → латиниця («ММ» → «mm»)."""
    return "".join(_TO_LATIN.get(char, char) for char in text.casefold())


def twin_classes(pattern: str) -> str:
    """Кожна літера-двійник патерна → клас (`мм` → `[мm][мm]`): збіг незалежно від письма."""
    return _fold_chars(pattern, set(_CONFUSABLE))


def fold_confusables(pattern: str, text: str) -> str | None:
    """Патерн, що не збігся з рядком лише через латиницю/кирилицю-двійників, — з класами `[xх]`.

    Пари додаються по одній, доки патерн не збіжеться; None — не допомогло."""
    present = [char for char in dict.fromkeys(pattern.casefold()) if char in _CONFUSABLE]
    row = pl.Series([text])
    folded: set[str] = set()
    for char in present:
        folded.add(char)
        candidate = _fold_chars(pattern, folded)
        try:
            check_pattern(candidate)
        except PatternError:
            return None
        if match_mask(row, candidate)[0]:
            return candidate
    return None


def _fold_chars(pattern: str, chars: set[str]) -> str:
    out, i, in_class = [], 0, False
    while i < len(pattern):
        char = pattern[i]
        if char == "\\":
            out.append(pattern[i : i + 2])
            i += 2
            continue
        twin = _CONFUSABLE.get(char.casefold()) if char.casefold() in chars else None
        if in_class:
            in_class = char != "]"
            out.append(char + twin if twin and in_class else char)
        elif char == "[":
            in_class = True
            out.append(char)
        elif twin:
            out.append(f"[{char}{twin}]")
        else:
            out.append(char)
        i += 1
    return "".join(out)


def extract_values(texts: pl.Series, pattern: str, value: str) -> pl.Series:
    """Значення правила для кожного рядка: `value` (або число з групи для шаблону) / null."""
    mask = match_mask(texts, pattern)
    if not is_template(value):
        return pl.select(pl.when(mask).then(pl.lit(value)).otherwise(None)).to_series()
    captured = texts.str.extract(full_pattern(pattern), 1)
    filled = [
        value.replace(VALUE_SLOT, number, 1) if hit and (number := canonical_number(raw)) else None
        for hit, raw in zip(mask.to_list(), captured.to_list(), strict=True)
    ]
    return pl.Series("value", filled, dtype=pl.String)


def has_digits(value: str) -> bool:
    return bool(_HAS_DIGIT.search(value))


def mixed_numbers(texts: pl.Series, pattern: str, limit: int = 2) -> list[str]:
    """Збіги патерна з різними числами (приклади). Для числового `value` такий патерн
    занадто широкий (наприклад, `\\d+\\s*г` одночасно зачепить і `400 г`, і `85 г`)."""
    matched = texts.filter(match_mask(texts, pattern)).str.extract(full_pattern(pattern), 0)
    # Набір чисел, а не порядок: «3050x2050» і «2050х3050» — ті самі числа, одне значення.
    signature = pl.Series(
        [
            "|".join(sorted(canonical_number(n) or n for n in numbers or []))
            for numbers in matched.str.extract_all(r"\d+(?:[.,]\d+)?").to_list()
        ],
        dtype=pl.String,
    )
    distinct = (
        pl.DataFrame({"match": matched, "sig": signature})
        .filter(pl.col("sig") != "")
        .unique("sig", maintain_order=True)
    )
    return distinct["match"].head(limit).to_list() if distinct.height > 1 else []


# ── Збереження ───────────────────────────────────────────────────────────────


def _atomic_write(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(suffix=".yml", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            yaml.safe_dump(data, handle, allow_unicode=True, sort_keys=False, width=10_000)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _read_yaml(path: Path) -> object:
    if not path.is_file():
        return None
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise PatternError(f"{path}: некоректний YAML — {exc}") from exc


def _validated(patterns: Iterable[object], source: Path) -> list[str]:
    result: list[str] = []
    for item in patterns:
        if not isinstance(item, str):
            raise PatternError(f"{source}: патерн має бути рядком, отримано {item!r}")
        cleaned = clean_pattern(item)
        try:
            check_pattern(cleaned)
        except PatternError as exc:
            raise PatternError(f"{source}: {item!r} — {exc}") from exc
        if cleaned not in result:
            result.append(cleaned)
    return result


class PatternList:
    """include_patterns.yml / exclude_patterns.yml — плаский список патернів."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.items: list[str] = []

    def load(self) -> PatternList:
        raw = _read_yaml(self.path)
        if raw is None:
            self.items = []
        elif isinstance(raw, list):
            self.items = _validated(raw, self.path)
        else:
            raise PatternError(f"{self.path}: очікується список патернів")
        return self

    def add(self, pattern: str) -> None:
        cleaned = clean_pattern(pattern)
        if cleaned not in self.items:
            self.items.append(cleaned)
        _atomic_write(self.path, self.items)

    def clear(self) -> None:
        self.items = []
        _atomic_write(self.path, self.items)

    def save(self) -> None:
        _atomic_write(self.path, self.items)


class ValuePatterns:
    """patterns.yml: характеристика → значення → список патернів."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, dict[str, list[str]]] = {}
        self._lock = threading.Lock()

    def load(self) -> ValuePatterns:
        raw = _read_yaml(self.path)
        if raw is None:
            self.data = {}
            return self
        if not isinstance(raw, dict):
            raise PatternError(f"{self.path}: очікується словник «характеристика → значення → патерни»")
        data: dict[str, dict[str, list[str]]] = {}
        for field, by_value in raw.items():
            if not isinstance(by_value, dict):
                raise PatternError(f"{self.path}: {field!r} має бути словником «значення → патерни»")
            data[str(field)] = {}
            for value, patterns in by_value.items():
                key = EMPTY_VALUE if value is None else str(value)
                if not isinstance(patterns, list):
                    raise PatternError(f"{self.path}: {field}/{value!r} має бути списком патернів")
                data[str(field)][key] = _validated(patterns, self.path)
        self.data = data
        return self

    def rules(self, field: str) -> list[tuple[str, str]]:
        """Пари (патерн, значення). Конкретні значення спершу, порожнє — наприкінці.
        Переможець визначається не порядком, а однозначністю збігу (див. parsing.replay)."""
        with self._lock:
            pairs = [(p, v) for v, patterns in self.data.get(field, {}).items() for p in patterns]
        return [r for r in pairs if r[1] != EMPTY_VALUE] + [r for r in pairs if r[1] == EMPTY_VALUE]

    def known_values(self, field: str) -> list[str]:
        with self._lock:
            values = self.data.get(field, {})
            return [value for value in values if value != EMPTY_VALUE and not is_template(value)]

    def add(self, field: str, value: str, pattern: str) -> None:
        cleaned = clean_pattern(pattern)
        with self._lock:
            patterns = self.data.setdefault(field, {}).setdefault(value, [])
            if cleaned not in patterns:
                patterns.append(cleaned)
            _atomic_write(self.path, self.data)

    def clear(self, field: str) -> None:
        with self._lock:
            self.data.pop(field, None)
            _atomic_write(self.path, self.data)

    def drop_values(self, field: str, keep: Callable[[str], bool]) -> list[str]:
        """Прибирає значення, яких більше не дозволяє конфіг; повертає їх."""
        with self._lock:
            by_value = self.data.get(field, {})
            dropped = [value for value in by_value if not keep(value)]
            for value in dropped:
                del by_value[value]
            if dropped:
                _atomic_write(self.path, self.data)
        return dropped

    def rename_values(self, field: str, rename: Callable[[str], str]) -> int:
        """Переписує збережені значення (єдиний формат); однакові після цього зливаються."""
        with self._lock:
            by_value = self.data.get(field, {})
            changed = sum(1 for value in by_value if rename(value) != value)
            if not changed:
                return 0
            merged: dict[str, list[str]] = {}
            for value, patterns in by_value.items():
                target = merged.setdefault(rename(value), [])
                target.extend(p for p in patterns if p not in target)
            self.data[field] = merged
            _atomic_write(self.path, self.data)
        return changed

    def save(self) -> None:
        with self._lock:
            _atomic_write(self.path, self.data)


# ── Рішення для окремих рядків ───────────────────────────────────────────────

FILTER_SECTION = "filter"
FIELDS_SECTION = "fields"


def row_key(text: str) -> str:
    """Стабільний короткий ключ опису (замість копії довгої декларації у yaml)."""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def row_keys(texts: pl.Series) -> pl.Series:
    return pl.Series("row_key", [row_key(t) for t in texts.to_list()], dtype=pl.String)


class RowMarks:
    """rows.yml: рішення, що стосуються лише одного точного опису, — за хешем, а не regex.

    `filter: {include|exclude: [хеш]}` — точний збіг, коли патерн моделі непридатний;
    `fields: {характеристика: {значення: [хеш]}}` — «значення немає» для цього рядка.
    `path=None` — лише в пам'яті (тести, виклики без проєкту)."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.data: dict[str, dict] = {FILTER_SECTION: {}, FIELDS_SECTION: {}}

    def load(self) -> RowMarks:
        raw = _read_yaml(self.path) if self.path else None
        self.data = {FILTER_SECTION: {}, FIELDS_SECTION: {}}
        if raw is None:
            return self
        if not isinstance(raw, dict):
            raise PatternError(f"{self.path}: очікується словник filter / fields")
        decisions = raw.get(FILTER_SECTION) or {}
        fields = raw.get(FIELDS_SECTION) or {}
        if not isinstance(decisions, dict) or not isinstance(fields, dict):
            raise PatternError(f"{self.path}: filter і fields мають бути словниками")
        self.data[FILTER_SECTION] = {str(k): _hashes(v, self.path) for k, v in decisions.items()}
        for field, by_value in fields.items():
            if not isinstance(by_value, dict):
                raise PatternError(f"{self.path}: fields/{field!r} має бути словником «значення → хеші»")
            self.data[FIELDS_SECTION][str(field)] = {
                (EMPTY_VALUE if v is None else str(v)): _hashes(h, self.path) for v, h in by_value.items()
            }
        return self

    def filter_keys(self, decision: str) -> set[str]:
        return set(self.data[FILTER_SECTION].get(decision, []))

    def field_keys(self, field: str, value: str = EMPTY_VALUE) -> set[str]:
        return set(self.data[FIELDS_SECTION].get(field, {}).get(value, []))

    def field_marks(self, field: str) -> dict[str, set[str]]:
        """Значення → хеші рядків для поля (порожнє значення — «значення немає»)."""
        return {value: set(keys) for value, keys in self.data[FIELDS_SECTION].get(field, {}).items()}

    def add_filter(self, decision: str, text: str) -> None:
        self._append(self.data[FILTER_SECTION].setdefault(decision, []), text)

    def add_field(self, field: str, text: str, value: str = EMPTY_VALUE) -> None:
        by_value = self.data[FIELDS_SECTION].setdefault(field, {})
        self._append(by_value.setdefault(value, []), text)

    def add_field_rows(self, field: str, rows: Iterable[tuple[str, str]]) -> None:
        """Багато рішень за раз (один запис файлу): пари «текст рядка → значення»."""
        by_value = self.data[FIELDS_SECTION].setdefault(field, {})
        for text, value in rows:
            keys = by_value.setdefault(value, [])
            key = row_key(text)
            if key not in keys:
                keys.append(key)
        self.save()

    def clear_filter(self) -> None:
        self.data[FILTER_SECTION] = {}
        self.save()

    def clear_field(self, field: str) -> None:
        self.data[FIELDS_SECTION].pop(field, None)
        self.save()

    def drop_field_values(self, field: str, keep: Callable[[str], bool]) -> list[str]:
        by_value = self.data[FIELDS_SECTION].get(field, {})
        dropped = [value for value in by_value if not keep(value)]
        for value in dropped:
            del by_value[value]
        if dropped:
            self.save()
        return dropped

    def rename_field_values(self, field: str, rename: Callable[[str], str]) -> int:
        by_value = self.data[FIELDS_SECTION].get(field, {})
        changed = sum(1 for value in by_value if rename(value) != value)
        if not changed:
            return 0
        merged: dict[str, list[str]] = {}
        for value, keys in by_value.items():
            target = merged.setdefault(rename(value), [])
            target.extend(k for k in keys if k not in target)
        self.data[FIELDS_SECTION][field] = merged
        self.save()
        return changed

    def save(self) -> None:
        if self.path is not None:
            _atomic_write(self.path, self.data)

    def add_field_key(self, field: str, key: str, value: str = EMPTY_VALUE) -> None:
        """Рішення за вже відомим хешем рядка (review: тексту рядка під рукою немає)."""
        keys = self.data[FIELDS_SECTION].setdefault(field, {}).setdefault(value, [])
        if key not in keys:
            keys.append(key)
        self.save()

    def _append(self, keys: list[str], text: str) -> None:
        key = row_key(text)
        if key not in keys:
            keys.append(key)
        self.save()


# ── Пропозиції на review ─────────────────────────────────────────────────────


class PendingStore:
    """pending.yml: відповіді моделі, які рушій не прийняв, — чекають рішення аналітика.

    `характеристика → хеш рядка → {text, value, pattern, reasons}`. approve у review стає
    точним рішенням для цього рядка в rows.yml; reject — точним «значення немає».
    `path=None` — лише в пам'яті (тести, виклики без проєкту)."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.data: dict[str, dict[str, dict[str, object]]] = {}

    def load(self) -> PendingStore:
        raw = _read_yaml(self.path) if self.path else None
        if raw is None:
            self.data = {}
            return self
        if not isinstance(raw, dict) or not all(isinstance(v, dict) for v in raw.values()):
            raise PatternError(f"{self.path}: очікується словник «характеристика → хеш → пропозиція»")
        self.data = {str(field): dict(entries) for field, entries in raw.items()}
        return self

    def propose(self, field: str, text: str, value: str, pattern: str, reasons: list[str]) -> None:
        self.data.setdefault(field, {})[row_key(text)] = {
            "text": text,  # повний рядок: аналітик має бачити, звідки модель взяла значення
            "value": value,
            "pattern": pattern,
            "reasons": list(dict.fromkeys(reasons)),
        }
        self.save()

    def items(self) -> list[tuple[str, str, dict[str, object]]]:
        return [(field, key, entry) for field, entries in self.data.items() for key, entry in entries.items()]

    def drop(self, field: str, keys: Iterable[str]) -> int:
        entries = self.data.get(field, {})
        gone = [key for key in keys if key in entries]
        for key in gone:
            del entries[key]
        if not entries:
            self.data.pop(field, None)
        if gone:
            self.save()
        return len(gone)

    def clear_field(self, field: str) -> None:
        if self.data.pop(field, None) is not None:
            self.save()

    def __len__(self) -> int:
        return sum(len(entries) for entries in self.data.values())

    def save(self) -> None:
        if self.path is not None:
            _atomic_write(self.path, self.data)


def _hashes(raw: object, source: Path | None) -> list[str]:
    if not isinstance(raw, list) or not all(isinstance(h, str) for h in raw):
        raise PatternError(f"{source}: очікується список хешів рядків")
    return list(dict.fromkeys(raw))


def is_literal_pattern(pattern: str) -> bool:
    """Патерн точного збігу з рядком (`^…$`), як його будує literal_pattern."""
    return pattern.startswith("^") and pattern.endswith("$") and not pattern.endswith(r"\$")
