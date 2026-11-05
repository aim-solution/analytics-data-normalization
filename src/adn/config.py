"""Конфіг ринку (`config.yaml`), який заповнює аналітик.

Рушій не знає нічого про конкретний ринок: усе, що йому відомо, — це `name`,
`description`, перелік характеристик (`fields`) і, за потреби, коди товару ринку (`codes`).
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

# Службові колонки, які ADN дописує у файл: з ними не можуть збігатися назви характеристик.
INCLUDE_COLUMN = "include"
# split: один рядок декларації → запис на кожен товар ринку.
ITEM_TEXT_COLUMN = "item_text"
SPLIT_COLUMNS = (
    "source_row",
    "item_no",
    "item_count",
    "item_share",
    "item_quantity",
    "item_unit",
    ITEM_TEXT_COLUMN,
    "split_status",
)
# Ключ рядка (хеш опису) і група research, за якою формула аркуша даних знаходить рядок у Catalog.
ADN_KEY_COLUMN = "adn_key"
ADN_GROUP_COLUMN = "adn_group"
RESERVED_COLUMNS = frozenset({INCLUDE_COLUMN, ADN_KEY_COLUMN, ADN_GROUP_COLUMN, *SPLIT_COLUMNS})
FIELD_TYPES = frozenset({"measure"})

NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ConfigError(ValueError):
    """Помилка конфігу з людським поясненням."""


class FieldKind(StrEnum):
    TEXT = "text"
    ENUM = "enum"
    MEASURE = "measure"


class MeasureDecl(BaseModel):
    """Поле-вимір: одне число з одиницею з hint. `from` — вивести зі значення іншої характеристики."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: Literal["measure"]
    hint: NonEmptyStr
    source: NonEmptyStr | None = Field(None, alias="from")


class EnumDecl(BaseModel):
    """Закритий перелік із правилом класифікації лише для цього поля (не роздуває інші промпти)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    values: list[NonEmptyStr]
    hint: str = ""
    source: NonEmptyStr | None = Field(None, alias="from")


class FieldSpec(BaseModel):
    """Характеристика товару: вільний опис, закритий перелік або вимір."""

    model_config = ConfigDict(frozen=True)

    name: str
    kind: FieldKind = FieldKind.TEXT
    hint: str = ""
    values: tuple[str, ...] = ()
    # Похідна характеристика: значення виводиться (LLM) зі значення іншої характеристики, а не з опису.
    source: str | None = None

    @property
    def is_derived(self) -> bool:
        return self.source is not None

    @property
    def is_closed(self) -> bool:
        return self.kind == FieldKind.ENUM

    @property
    def is_measure(self) -> bool:
        return self.kind == FieldKind.MEASURE

    def canonical(self, raw: str) -> str | None:
        """Значення зі списку (без урахування регістру) або None, якщо його там немає."""
        lookup = {v.casefold(): v for v in self.values}
        return lookup.get(raw.strip().casefold())


class MarketConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: NonEmptyStr
    description: NonEmptyStr
    fields: dict[NonEmptyStr, NonEmptyStr | list[NonEmptyStr] | EnumDecl | MeasureDecl] = {}
    codes: list[str] = []  # початки кодів товару (УКТЗЕД) ринку; інші рядки filter вирішує без LLM

    @field_validator("codes", mode="before")
    @classmethod
    def _check_codes(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        codes = ["".join(ch for ch in str(code) if ch.isdigit()) for code in value]
        if not all(codes):
            raise ValueError("codes: кожен код має містити цифри")
        return codes

    @field_validator("fields", mode="before")
    @classmethod
    def _check_fields(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        seen: set[str] = set()
        for name, spec in value.items():
            if not isinstance(name, str):
                continue
            key = name.casefold()
            if key in seen:
                raise ValueError(f"характеристика {name!r} повторюється")
            seen.add(key)
            if key in RESERVED_COLUMNS:
                raise ValueError(f"назва {name!r} зарезервована під службову колонку")
            values = spec.get("values") if isinstance(spec, dict) and "type" not in spec else spec
            if isinstance(values, list):
                if not values:
                    raise ValueError(f"{name!r}: перелік значень порожній")
                labels = [str(v) for v in values]
                if len({v.casefold() for v in labels}) != len(labels):
                    raise ValueError(f"{name!r}: значення у переліку повторюються")
            elif isinstance(spec, dict) and "values" not in spec:
                kind = spec.get("type")
                if kind not in FIELD_TYPES:
                    allowed = ", ".join(sorted(FIELD_TYPES))
                    raise ValueError(f"{name!r}: type має бути {allowed}")
                if not str(spec.get("hint") or "").strip():
                    raise ValueError(f"{name!r}: для type: {kind} потрібен hint")
        return value

    @model_validator(mode="after")
    def _check_sources(self) -> MarketConfig:
        specs = {spec.name: spec for spec in self.field_specs()}
        for spec in specs.values():
            if spec.source is None:
                continue
            origin = specs.get(spec.source)
            if origin is None:
                raise ValueError(f"{spec.name!r}: from — немає характеристики {spec.source!r}")
            if origin.name == spec.name or origin.is_derived:
                raise ValueError(f"{spec.name!r}: from має вказувати на звичайну (не похідну) характеристику")
        return self

    def field_specs(self) -> list[FieldSpec]:
        specs: list[FieldSpec] = []
        for name, spec in self.fields.items():
            if isinstance(spec, list):
                specs.append(FieldSpec(name=name, kind=FieldKind.ENUM, values=tuple(spec)))
            elif isinstance(spec, EnumDecl):
                specs.append(
                    FieldSpec(
                        name=name,
                        kind=FieldKind.ENUM,
                        hint=spec.hint,
                        values=tuple(spec.values),
                        source=spec.source,
                    )
                )
            elif isinstance(spec, MeasureDecl):
                specs.append(
                    FieldSpec(name=name, kind=FieldKind.MEASURE, hint=spec.hint, source=spec.source)
                )
            else:
                specs.append(FieldSpec(name=name, kind=FieldKind.TEXT, hint=spec))
        return specs


def load_config(path: Path, *, require_fields: bool = False) -> MarketConfig:
    """Читає та валідує config.yaml. `require_fields` — для команд, що розбирають поля."""
    if not path.is_file():
        raise ConfigError(f"Конфіг не знайдено: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: некоректний YAML — {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: очікується YAML-словник з ключами name, description, fields")
    try:
        config = MarketConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"{path}:\n{_format_errors(exc)}") from exc
    if require_fields and not config.fields:
        raise ConfigError(f"{path}: розділ `fields` порожній — нічого розбирати")
    return config


def _format_errors(exc: ValidationError) -> str:
    lines: Sequence[str] = [
        f"  • {'.'.join(str(p) for p in err['loc']) or '(корінь)'}: {err['msg']}" for err in exc.errors()
    ]
    return "\n".join(lines)
