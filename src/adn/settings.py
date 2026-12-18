"""Налаштування LLM із оточення / `.env` (змінна шела перекриває `.env`)."""

from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class LLMSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", populate_by_name=True
    )

    provider: Literal["vertex", "gemini"] = Field("vertex", validation_alias="LLM_PROVIDER")

    # Vertex AI (ADC: `gcloud auth application-default login`)
    project: str | None = Field(None, validation_alias="GOOGLE_CLOUD_PROJECT")
    location: str = Field("us-central1", validation_alias="GOOGLE_CLOUD_LOCATION")
    # Gemini Developer API (альтернатива Vertex)
    api_key: str | None = Field(None, validation_alias="GEMINI_API_KEY")

    model: str = Field(
        "gemini-2.5-flash",
        validation_alias=AliasChoices("LLM_MODEL", "VERTEX_MODEL"),
    )
    # Модель для окремої команди; порожньо — LLM_MODEL. Напр. дешевша для filter, сильніша для parse.
    model_filter: str | None = Field(None, validation_alias="LLM_MODEL_FILTER")
    model_split: str | None = Field(None, validation_alias="LLM_MODEL_SPLIT")
    model_parse: str | None = Field(None, validation_alias="LLM_MODEL_PARSE")
    # Research (пошук у вебі за припущеннями): модель з Google Search grounding; порожньо — модель parse.
    model_research: str | None = Field(None, validation_alias="LLM_MODEL_RESEARCH")
    temperature: float = Field(
        0.0,
        ge=0,
        le=2,
        validation_alias=AliasChoices("LLM_TEMPERATURE", "VERTEX_TEMPERATURE"),
    )
    timeout_sec: float = Field(
        30.0,
        gt=0,
        validation_alias=AliasChoices("LLM_TIMEOUT", "VERTEX_TIMEOUT"),
    )
    retries: int = Field(
        2,
        ge=0,
        le=10,
        validation_alias=AliasChoices("LLM_RETRIES", "VERTEX_RETRIES"),
    )

    # Бюджет «роздумів» Gemini 2.5: модель зважує, що за товар у рядку, а не лише збіг слів із
    # конфігом. 0 вимикає їх; -1 — динамічний; порожнє значення не передається в API.
    # Роздуми тарифікуються як вихідні токени.
    thinking_budget: int | None = Field(1024, validation_alias="LLM_THINKING_BUDGET")
    # Ліміт самої відповіді (JSON). Бюджет роздумів клієнт додає зверху (llm.output_limit).
    max_output_tokens: int = Field(512, gt=0, validation_alias="LLM_MAX_OUTPUT_TOKENS")

    # Ціни за 1M токенів, USD (для підсумку витрат). Типово — gemini-2.5-flash.
    price_input_1m: float | None = Field(None, ge=0, validation_alias="LLM_PRICE_INPUT_1M")
    price_output_1m: float | None = Field(None, ge=0, validation_alias="LLM_PRICE_OUTPUT_1M")
    # Ціна 1000 пошукових запитів Google Search grounding (research), USD.
    price_search_1k: float | None = Field(None, ge=0, validation_alias="LLM_PRICE_SEARCH_1K")

    @field_validator(
        "project",
        "api_key",
        "thinking_budget",
        "model_filter",
        "model_split",
        "model_parse",
        "model_research",
        mode="before",
    )
    @classmethod
    def _blank_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    def for_command(self, command: str) -> LLMSettings:
        """Налаштування з моделлю цієї команди (filter / split / parse / research), якщо її задано."""
        model = getattr(self, f"model_{command}", None)
        return self.model_copy(update={"model": model}) if model else self


def load_llm_settings(**overrides: object) -> LLMSettings:
    settings = LLMSettings()
    clean = {k: v for k, v in overrides.items() if v is not None}
    return settings.model_copy(update=clean) if clean else settings
