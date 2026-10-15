"""Конфіг ринку (`config.yaml`), який заповнює аналітик.

Рушій не знає нічого про конкретний ринок: усе, що йому відомо, — це `name`,
`description` та перелік характеристик (`fields`).
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, field_validator

# Службові колонки, які ADN дописує у файл: з ними не можуть збігатися назви характеристик.
INCLUDE_COLUMN = "include"
RESERVED_COLUMNS = frozenset({INCLUDE_COLUMN})

NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ConfigError(ValueError):
    """Помилка конфігу з людським поясненням."""


class FieldSpec(BaseModel):
    """Характеристика товару: вільний опис або закритий перелік значень."""

    model_config = ConfigDict(frozen=True)

    name: str
    hint: str = ""
    values: tuple[str, ...] = ()

    @property
    def is_closed(self) -> bool:
        return bool(self.values)

    def canonical(self, raw: str) -> str | None:
        """Значення зі списку (без урахування регістру) або None, якщо його там немає."""
        lookup = {v.casefold(): v for v in self.values}
        return lookup.get(raw.strip().casefold())


class MarketConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: NonEmptyStr
    description: NonEmptyStr
    fields: dict[NonEmptyStr, NonEmptyStr | list[NonEmptyStr]] = {}

    @field_validator("fields")
    @classmethod
    def _check_fields(cls, value: dict[str, str | list[str]]) -> dict[str, str | list[str]]:
        seen: set[str] = set()
        for name, spec in value.items():
            key = name.casefold()
            if key in seen:
                raise ValueError(f"характеристика {name!r} повторюється")
            seen.add(key)
            if name.casefold() in RESERVED_COLUMNS:
                raise ValueError(f"назва {name!r} зарезервована під службову колонку")
            if isinstance(spec, list):
                if not spec:
                    raise ValueError(f"{name!r}: перелік значень порожній")
                if len({v.casefold() for v in spec}) != len(spec):
                    raise ValueError(f"{name!r}: значення у переліку повторюються")
        return value

    def field_specs(self) -> list[FieldSpec]:
        return [
            FieldSpec(name=name, values=tuple(spec))
            if isinstance(spec, list)
            else FieldSpec(name=name, hint=spec)
            for name, spec in self.fields.items()
        ]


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
