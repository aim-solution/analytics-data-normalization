"""LLM-клієнт: Gemini (Vertex AI або Developer API) зі структурованою відповіддю й обліком вартості."""

from __future__ import annotations

import threading
import time
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from pydantic import BaseModel

from adn.settings import LLMSettings

# google-auth попереджає, що вхід через `gcloud auth application-default login` не має quota project.
# Для Vertex це інформація без дії для аналітика (квота йде на проєкт із GOOGLE_CLOUD_PROJECT), а
# виставляти quota project не можна: потрібне право serviceusage.services.use, якого немає в «Vertex AI User».
# Справжні збої прав і квоти пояснює doctor.explain_llm_error.
_QUOTA_WARNING = "Your application has authenticated using end user credentials from Google Cloud SDK"


def quiet_known_warnings() -> None:
    warnings.filterwarnings("ignore", message=_QUOTA_WARNING, category=UserWarning)


quiet_known_warnings()


class LLMError(RuntimeError):
    """Збій транспорту / автентифікації / квоти — відновлення неможливе."""


# Роздуми Gemini входять у ліміт вихідних токенів. LLM_MAX_OUTPUT_TOKENS — ліміт самої відповіді,
# тож бюджет роздумів додається зверху: інакше вони з'їдають ліміт, і JSON обривається.
DYNAMIC_THINKING_RESERVE = 8192  # роздуми без явного бюджету (-1 або не передано)


def output_limit(settings: LLMSettings, answer_tokens: int | None = None) -> int:
    """Ліміт вихідних токенів запиту: відповідь + роздуми."""
    answer = answer_tokens or settings.max_output_tokens
    thinking = settings.thinking_budget
    if thinking == 0:
        return answer
    return answer + (thinking if thinking and thinking > 0 else DYNAMIC_THINKING_RESERVE)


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

    def cost(self, price_input_1m: float | None, price_output_1m: float | None) -> float | None:
        """USD або None, якщо ціни не задано. «Роздуми» — вихідні токени; кеш не дисконтується."""
        if price_input_1m is None or price_output_1m is None:
            return None
        billed_out = self.output_tokens + self.thinking_tokens
        return (self.input_tokens * price_input_1m + billed_out * price_output_1m) / 1_000_000


class LLMClient(Protocol):
    model: str
    usage: Usage

    def cost(self) -> float | None: ...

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
                    "Заповніть .env (створіть його командою `adn init`)."
                )
            self._client = genai.Client(
                vertexai=True,
                project=settings.project,
                location=settings.location,
                http_options=http_options,
            )

    def cost(self) -> float | None:
        return self.usage.cost(self.settings.price_input_1m, self.settings.price_output_1m)

    def generate(
        self, *, system: str, prompt: str, schema: type[BaseModel], max_output_tokens: int | None = None
    ) -> str:
        limit = output_limit(self.settings, max_output_tokens)
        response = self._generate(system, prompt, schema, limit)
        if self._truncated(response):
            # Відповідь обірвано лімітом: один повтор із подвоєним лімітом, а не та сама помилка знову.
            response = self._generate(system, prompt, schema, limit * 2)
        return response.text or ""

    def _truncated(self, response: object) -> bool:
        candidates = getattr(response, "candidates", None) or []
        return bool(candidates) and candidates[0].finish_reason == self._types.FinishReason.MAX_TOKENS

    def _generate(self, system: str, prompt: str, schema: type[BaseModel], limit: int) -> object:
        types = self._types
        s = self.settings
        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=s.temperature,
            max_output_tokens=limit,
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
        return response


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
        return self._client.cost() if self._client else None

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
