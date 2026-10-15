"""Патерни: перевірка, застосування (Polars/Rust regex) і збереження у YAML.

Єдиний рушій регулярних виразів — Rust `regex` у Polars: лінійний час (без ReDoS),
Unicode, без lookaround і backreferences. Усі патерни застосовуються без урахування регістру.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Iterable
from pathlib import Path

import polars as pl
import yaml

CASE_INSENSITIVE = "(?i)"
# Значення без характеристики. Ключ у patterns.yml для «значення немає».
EMPTY_VALUE = ""

_LEADING_CI_FLAG = re.compile(r"^(?:\(\?i\))+")
_HAS_DIGIT = re.compile(r"\d")


class PatternError(ValueError):
    """Патерн некоректний або непридатний для застосування."""


def clean_pattern(pattern: str) -> str:
    """Прибирає зайві пробіли та дубльований прапорець (?i) на початку."""
    return _LEADING_CI_FLAG.sub("", pattern.strip())


def full_pattern(pattern: str) -> str:
    return CASE_INSENSITIVE + clean_pattern(pattern)


def literal_pattern(text: str) -> str:
    """Патерн повного точного збігу з рядком (запасний варіант, коли LLM не дала придатного)."""
    return "^" + re.sub(r"([\\.+*?()|\[\]{}^$#&~-])", r"\\\1", text) + "$"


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


def extract_values(texts: pl.Series, pattern: str, value: str) -> pl.Series:
    """Повертає серію, де рядкам зі збігом `pattern` присвоєно `value`, іншим — null."""
    mask = match_mask(texts, pattern)
    return pl.select(pl.when(mask).then(pl.lit(value)).otherwise(None)).to_series()


def has_digits(value: str) -> bool:
    return bool(_HAS_DIGIT.search(value))


def mixed_numbers(texts: pl.Series, pattern: str, limit: int = 2) -> list[str]:
    """Збіги патерна з різними числами (приклади). Для числового `value` такий патерн
    занадто широкий (наприклад, `\\d+\\s*г` одночасно зачепить і `400 г`, і `85 г`)."""
    matched = texts.filter(match_mask(texts, pattern)).str.extract(full_pattern(pattern), 0)
    signature = matched.str.extract_all(r"\d+(?:[.,]\d+)?").list.join("|")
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
        """Пари (патерн, значення): спершу конкретні значення (порядок файлу, перший збіг виграє),
        наприкінці — «порожнє» значення: воно лише заповнює те, що не отримало значення."""
        pairs = [(p, v) for v, patterns in self.data.get(field, {}).items() for p in patterns]
        return [r for r in pairs if r[1] != EMPTY_VALUE] + [r for r in pairs if r[1] == EMPTY_VALUE]

    def add(self, field: str, value: str, pattern: str) -> None:
        cleaned = clean_pattern(pattern)
        patterns = self.data.setdefault(field, {}).setdefault(value, [])
        if cleaned not in patterns:
            patterns.append(cleaned)
        self.save()

    def clear(self, field: str) -> None:
        self.data.pop(field, None)
        self.save()

    def save(self) -> None:
        _atomic_write(self.path, self.data)
