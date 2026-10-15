"""Схеми відповідей LLM. Вони ж передаються Gemini як `response_schema` (structured output)."""

from __future__ import annotations

import json
import re
from typing import TypeVar

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator


class ResponseError(ValueError):
    """Відповідь LLM не пройшла валідацію. Текст помилки повертається моделі для виправлення."""


def _blank_to_none(value: object) -> object:
    return None if isinstance(value, str) and not value.strip() else value


class FilterAnswer(BaseModel):
    """remove-redundant: рівно один із патернів (що саме — рішення щодо рядка)."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    include_pattern: str | None = None
    exclude_pattern: str | None = None

    _blank = field_validator("include_pattern", "exclude_pattern", mode="before")(_blank_to_none)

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

    _blank = field_validator("value", mode="before")(_blank_to_none)


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


M = TypeVar("M", bound=BaseModel)


def parse_answer(model: type[M], raw: str) -> M:
    """JSON → модель; будь-яка помилка перетворюється на ResponseError з поясненням."""
    text = _FENCE.sub("", raw.strip())
    if not text:
        raise ResponseError("порожня відповідь; потрібен JSON-об'єкт")
    try:
        return model.model_validate_json(text)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(map(str, e['loc'])) or 'відповідь'}: {e['msg']}" for e in exc.errors()
        )
        raise ResponseError(details) from exc
    except json.JSONDecodeError as exc:
        raise ResponseError(f"невалідний JSON: {exc}") from exc
