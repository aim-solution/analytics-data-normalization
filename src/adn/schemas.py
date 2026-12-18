"""Схеми відповідей LLM. Вони ж передаються Gemini як `response_schema` (structured output)."""

from __future__ import annotations

import json
import re
from typing import Literal, TypeVar

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator

JSON_ERROR_PREFIX = "невалідний JSON"
_CUT_OFF = "відповідь обірвана або порожня (не JSON)"


class ResponseError(ValueError):
    """Відповідь LLM не пройшла валідацію. Текст помилки повертається моделі для виправлення.

    `reason` — те саме коротко для аналітика в лозі: що не так із відповіддю, без інструкцій моделі."""

    def __init__(self, message: str, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason or message


class RecheckRequest(ResponseError):
    """Відповідь коректна, але її варто перепитати один раз. Не витрачає семантичні retries."""


def is_json_error(message: str | None) -> bool:
    """Обрізаний або порожній JSON — збій генерації, не семантична помилка патерна."""
    if not message:
        return False
    return message.startswith(JSON_ERROR_PREFIX) or message.startswith("порожня відповідь")


def _json_invalid_detail(exc: ValidationError) -> str | None:
    for err in exc.errors():
        if err.get("type") != "json_invalid":
            continue
        ctx = err.get("ctx") or {}
        detail = ctx.get("error") or err.get("msg")
        return str(detail) if detail else "синтаксична помилка"
    return None


def _blank_to_none(value: object) -> object:
    return None if isinstance(value, str) and not value.strip() else value


# Модель пише regex `\b` у JSON без подвоєння зворотної риски, і JSON читає його як backspace
# (U+0008): патерн тоді не збігається ні з чим. У тексті описів цих символів не буває.
_JSON_ESCAPES = {"\b": r"\b", "\f": r"\f"}


def _restore_regex(value: object) -> object:
    if not isinstance(value, str):
        return value
    for char, escape in _JSON_ESCAPES.items():
        value = value.replace(char, escape)
    return _blank_to_none(value)


class FilterAnswer(BaseModel):
    """filter: рівно один із патернів (що саме — рішення щодо рядка)."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    include_pattern: str | None = None
    exclude_pattern: str | None = None

    _blank = field_validator("include_pattern", "exclude_pattern", mode="before")(_restore_regex)

    @model_validator(mode="after")
    def _exactly_one(self) -> FilterAnswer:
        if (self.include_pattern is None) == (self.exclude_pattern is None):
            raise ValueError("потрібен рівно один із include_pattern / exclude_pattern, другий — null")
        return self

    @property
    def include(self) -> bool:
        return self.include_pattern is not None

    @property
    def pattern(self) -> str:
        return self.include_pattern or self.exclude_pattern or ""


class ExtractAnswer(BaseModel):
    """parse: патерн, що знаходить підстави для значення, і саме значення (null — немає)."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    pattern: str
    value: str | None = None
    # measure: число з групи × scale = value (рядок пише іншу одиницю, ніж hint). Одиниць рушій не знає.
    scale: float | None = None

    _blank = field_validator("value", mode="before")(_blank_to_none)
    _regex = field_validator("pattern", mode="before")(_restore_regex)

    @field_validator("scale")
    @classmethod
    def _positive(cls, value: float | None) -> float | None:
        if value is not None and value <= 0:
            raise ValueError("scale має бути додатним числом або null")
        return None if value == 1 else value


class ResearchItem(BaseModel):
    """research: припущення про одну невизначену характеристику рядка."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    field: str
    value: str | None = None
    basis: str = ""  # коротко: на чому припущення і яке джерело його підтверджує
    # high — джерело прямо про цей товар; medium — про лінійку/виробника; low — за аналогами
    confidence: Literal["high", "medium", "low"] | None = None

    @field_validator("confidence", mode="before")
    @classmethod
    def _confidence(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) and value.strip() else None

    _blank = field_validator("value", mode="before")(_blank_to_none)


class ResearchAnswer(BaseModel):
    """research: припущення по всіх запитаних характеристиках одного товару."""

    model_config = ConfigDict(extra="ignore")

    items: list[ResearchItem]


class ResearchGroup(BaseModel):
    """research: описи, які відповідає один пошук (той самий товар чи лінійка виробника)."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    subject: str  # що ідентифікує товар для пошуку: виробник + лінійка/модель
    rows: list[int]
    researchable: bool = True  # false — у рядках немає за чим шукати (немає виробника, моделі)
    fields: list[str] = []  # які з відсутніх характеристик пошук за subject може встановити


class GroupAnswer(BaseModel):
    """research: групи невирішених описів."""

    model_config = ConfigDict(extra="ignore")

    groups: list[ResearchGroup]


class DeriveItem(BaseModel):
    """Похідна характеристика: значення для одного значення характеристики-джерела."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: int
    value: str | None = None

    _blank = field_validator("value", mode="before")(_blank_to_none)


class DeriveAnswer(BaseModel):
    model_config = ConfigDict(extra="ignore")

    items: list[DeriveItem]


class SplitItem(BaseModel):
    """split: один товар декларації — маркер початку (дослівно з рядка) і його кількість."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    start: str
    target: bool
    quantity: float | None = None
    unit: str | None = None  # одиниця як короткий символ (m3, kg, pcs …): рушій її не тлумачить

    @field_validator("unit", mode="before")
    @classmethod
    def _unit(cls, value: object) -> object:
        """Однакове написання одиниці в усіх товарах рядка: регістр і ³/² не важать."""
        if not isinstance(value, str) or not value.strip():
            return None
        return value.strip().casefold().replace("³", "3").replace("²", "2")


class SplitAnswer(BaseModel):
    """split: товари рядка по порядку і початок спільного «хвоста» (виробник, ТУ, країна)."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    items: list[SplitItem]
    footer_start: str | None = None

    _blank = field_validator("footer_start", mode="before")(_blank_to_none)


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


M = TypeVar("M", bound=BaseModel)


def parse_answer(model: type[M], raw: str) -> M:
    """JSON → модель; будь-яка помилка перетворюється на ResponseError з поясненням."""
    text = _FENCE.sub("", raw.strip())
    if not text:
        raise ResponseError("порожня відповідь; потрібен JSON-об'єкт", _CUT_OFF)
    try:
        return model.model_validate_json(text)
    except ValidationError as exc:
        json_detail = _json_invalid_detail(exc)
        if json_detail:
            raise ResponseError(f"{JSON_ERROR_PREFIX}: {json_detail}", _CUT_OFF) from exc
        details = "; ".join(
            f"{'.'.join(map(str, e['loc'])) or 'відповідь'}: {e['msg']}" for e in exc.errors()
        )
        raise ResponseError(details, f"відповідь не за схемою ({details})") from exc
    except json.JSONDecodeError as exc:
        raise ResponseError(f"{JSON_ERROR_PREFIX}: {exc.msg}", _CUT_OFF) from exc
