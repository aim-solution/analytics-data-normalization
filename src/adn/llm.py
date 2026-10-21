"""LLM-клієнт: Gemini (Vertex AI або Developer API) зі структурованою відповіддю й обліком вартості."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from pydantic import BaseModel

from adn.settings import LLMSettings


class LLMError(RuntimeError):
    """Збій транспорту / автентифікації / квоти — відновлення неможливе."""


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cached_tokens: int = 0
    seconds: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def add(
        self,
        *,
        input_tokens: int,
        output_tokens: int,
        thinking_tokens: int = 0,
        cached_tokens: int = 0,
        seconds: float = 0.0,
    ) -> None:
        with self._lock:
            self.calls += 1
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens
            self.thinking_tokens += thinking_tokens
            self.cached_tokens += cached_tokens
            self.seconds += seconds

    def cost(self, price_input_1m: float, price_output_1m: float) -> float:
        """USD. «Роздуми» тарифікуються як вихідні токени; кеш не дисконтується (верхня оцінка)."""
        billed_out = self.output_tokens + self.thinking_tokens
        return (self.input_tokens * price_input_1m + billed_out * price_output_1m) / 1_000_000


class LLMClient(Protocol):
    model: str
    usage: Usage

    def cost(self) -> float: ...

    def generate(
        self, *, system: str, prompt: str, schema: type[BaseModel], max_output_tokens: int | None = None
    ) -> str:
        """Повертає сирий JSON-текст відповіді (валідація — на боці викликача)."""
        ...


class GeminiClient:
    def __init__(self, settings: LLMSettings) -> None:
        # Імпорт тут: `adn --help` та команди без LLM не мають платити за завантаження SDK.
        from google import genai
        from google.genai import types

        self._types = types
        self.settings = settings
        self.model = settings.model
        self.usage = Usage()

        http_options = types.HttpOptions(
            timeout=int(settings.timeout_sec * 1000),
            retry_options=types.HttpRetryOptions(
                attempts=settings.retries + 1,
                initial_delay=1.0,
                max_delay=15.0,
                http_status_codes=[408, 429, 500, 502, 503, 504],
            ),
        )
        if settings.provider == "gemini":
            if not settings.api_key:
                raise LLMError("LLM_PROVIDER=gemini, але GEMINI_API_KEY не задано (.env).")
            self._client = genai.Client(api_key=settings.api_key, http_options=http_options)
        else:
            if not settings.project:
                raise LLMError(
                    "LLM_PROVIDER=vertex, але GOOGLE_CLOUD_PROJECT не задано. "
                    "Заповніть .env (див. .env.example)."
                )
            self._client = genai.Client(
                vertexai=True,
                project=settings.project,
                location=settings.location,
                http_options=http_options,
            )

    def cost(self) -> float:
        return self.usage.cost(self.settings.price_input_1m, self.settings.price_output_1m)

    def generate(
        self, *, system: str, prompt: str, schema: type[BaseModel], max_output_tokens: int | None = None
    ) -> str:
        types = self._types
        s = self.settings
        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=s.temperature,
            max_output_tokens=max_output_tokens or s.max_output_tokens,
            response_mime_type="application/json",
            response_schema=schema,
            thinking_config=(
                types.ThinkingConfig(thinking_budget=s.thinking_budget)
                if s.thinking_budget is not None
                else None
            ),
        )
        started = time.perf_counter()
        try:
            response = self._client.models.generate_content(model=self.model, contents=prompt, config=config)
        except Exception as exc:
            raise LLMError(_explain(exc)) from exc

        meta = response.usage_metadata
        self.usage.add(
            input_tokens=(meta.prompt_token_count or 0) if meta else 0,
            output_tokens=(meta.candidates_token_count or 0) if meta else 0,
            thinking_tokens=(meta.thoughts_token_count or 0) if meta else 0,
            cached_tokens=(meta.cached_content_token_count or 0) if meta else 0,
            seconds=time.perf_counter() - started,
        )
        return response.text or ""


def _explain(exc: Exception) -> str:
    name = type(exc).__name__
    text = str(exc)
    if "DefaultCredentialsError" in name or "default credentials" in text.lower():
        return "Немає облікових даних Google Cloud. Виконайте: gcloud auth application-default login"
    return f"{name}: {text}"


class LazyClient:
    """Створює справжній клієнт під час першого запиту: прогін без викликів LLM
    (усе закрито збереженими патернами, `--max-calls 0`) не вимагає облікових даних."""

    def __init__(self, settings: LLMSettings, factory: Callable[[LLMSettings], LLMClient]) -> None:
        self.settings = settings
        self.model = settings.model
        self._factory = factory
        self._client: LLMClient | None = None
        self._idle = Usage()
        self._init_lock = threading.Lock()

    @property
    def usage(self) -> Usage:
        return self._client.usage if self._client else self._idle

    def cost(self) -> float:
        return self._client.cost() if self._client else 0.0

    def generate(
        self, *, system: str, prompt: str, schema: type[BaseModel], max_output_tokens: int | None = None
    ) -> str:
        if self._client is None:
            with self._init_lock:
                if self._client is None:
                    self._client = self._factory(self.settings)
        return self._client.generate(
            system=system, prompt=prompt, schema=schema, max_output_tokens=max_output_tokens
        )


def create_client(settings: LLMSettings) -> LLMClient:
    return LazyClient(settings, GeminiClient)
