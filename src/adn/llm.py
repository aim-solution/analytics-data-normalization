"""LLM-клієнт: Gemini (Vertex AI або Developer API) зі структурованою відповіддю й обліком вартості."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Protocol

from pydantic import BaseModel

from adn.settings import LLMSettings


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
    searches: int = 0  # пошукових запитів Google Search grounding (тарифікуються окремо від токенів)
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

    def add_searches(self, count: int) -> None:
        with self._lock:
            self.searches += count

    def cost(
        self,
        price_input_1m: float | None,
        price_output_1m: float | None,
        price_search_1k: float | None = None,
    ) -> float | None:
        """USD або None, якщо ціни токенів не задано. «Роздуми» — вихідні токени; кеш не
        дисконтується. Пошуки grounding додаються, коли задано їхню ціну (безкоштовна квота не
        віднімається: оцінка — верхня межа)."""
        if price_input_1m is None or price_output_1m is None:
            return None
        billed_out = self.output_tokens + self.thinking_tokens
        tokens = (self.input_tokens * price_input_1m + billed_out * price_output_1m) / 1_000_000
        return tokens + self.search_cost(price_search_1k)

    def search_cost(self, price_search_1k: float | None) -> float:
        return self.searches * price_search_1k / 1000 if price_search_1k else 0.0


class LLMClient(Protocol):
    model: str
    usage: Usage

    def cost(self) -> float | None: ...

    def generate(
        self, *, system: str, prompt: str, schema: type[BaseModel], max_output_tokens: int | None = None
    ) -> str:
        """Повертає сирий JSON-текст відповіді (валідація — на боці викликача)."""
        ...

    def research(self, *, system: str, prompt: str) -> ResearchFindings:
        """Пошук у вебі з Google Search grounding: вільний текст і джерела, без JSON-схеми."""
        ...


@dataclass(frozen=True)
class ResearchSource:
    title: str
    url: str  # посилання, яке дав пошук (для Google — редирект на сторінку джерела)


@dataclass(frozen=True)
class ResearchFindings:
    text: str
    sources: tuple[ResearchSource, ...] = ()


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
        s = self.settings
        return self.usage.cost(s.price_input_1m, s.price_output_1m, s.price_search_1k)

    def generate(
        self, *, system: str, prompt: str, schema: type[BaseModel], max_output_tokens: int | None = None
    ) -> str:
        limit = output_limit(self.settings, max_output_tokens)
        response = self._generate(system, prompt, schema, limit)
        if self._truncated(response):
            # Відповідь обірвано лімітом: один повтор із подвоєним лімітом, а не та сама помилка знову.
            response = self._generate(system, prompt, schema, limit * 2)
        return response.text or ""

    def research(self, *, system: str, prompt: str) -> ResearchFindings:
        """Grounded-відповідь: текст моделі та сторінки, на які вона спиралась.

        JSON-схему тут не передаємо: поєднання Google Search з response_schema не підтверджене,
        тож структуру (value / basis) витягує окремий виклик `generate` без інструментів."""
        types = self._types
        s = self.settings
        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=s.temperature,
            max_output_tokens=output_limit(s),
            tools=[types.Tool(google_search=types.GoogleSearch())],
            thinking_config=(
                types.ThinkingConfig(thinking_budget=s.thinking_budget)
                if s.thinking_budget is not None
                else None
            ),
        )
        response = self._call(s.model_research or self.model, prompt, config)  # LLM_MODEL_RESEARCH
        candidates = getattr(response, "candidates", None) or []
        grounding = getattr(candidates[0], "grounding_metadata", None) if candidates else None
        # Тарифікується кожен пошуковий запит, який модель зробила (у відповіді — їхній список).
        self.usage.add_searches(len(getattr(grounding, "web_search_queries", None) or []))
        sources: list[ResearchSource] = []
        for chunk in getattr(grounding, "grounding_chunks", None) or []:
            web = getattr(chunk, "web", None)
            if web is not None and (web.uri or web.title):
                sources.append(ResearchSource(title=web.title or web.domain or "", url=web.uri or ""))
        return ResearchFindings(text=response.text or "", sources=resolve_sources(sources))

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
        return self._call(self.model, prompt, config)

    def _call(self, model: str, prompt: str, config: object) -> object:
        """Виклик моделі з обліком токенів і часу."""
        started = time.perf_counter()
        try:
            response = self._client.models.generate_content(model=model, contents=prompt, config=config)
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


MAX_SOURCES = 5  # джерел на опис: аналітикові досить кількох сторінок, решта — повтори
_REDIRECT_TIMEOUT = 5.0


def resolve_sources(sources: list[ResearchSource]) -> tuple[ResearchSource, ...]:
    """Посилання grounding — тимчасові редиректи Google; аналітикові потрібна сама сторінка.

    Один HEAD без переходу: адреса з заголовка Location. Не вдалося — лишається редирект."""
    import httpx  # залежність google-genai; лише коли є що розв'язувати

    unique = list(dict.fromkeys(sources))
    if not unique:
        return ()

    def resolve(source: ResearchSource) -> ResearchSource:
        if not source.url:
            return source
        try:
            with httpx.Client(follow_redirects=False, timeout=_REDIRECT_TIMEOUT) as client:
                location = client.head(source.url).headers.get("location")
        except httpx.HTTPError:
            return source
        return ResearchSource(source.title, location) if location else source

    with ThreadPoolExecutor(max_workers=8) as pool:
        resolved = list(pool.map(resolve, unique))
    by_url = {source.url: source for source in resolved}  # той самий URL з різних фрагментів — один
    return tuple(list(by_url.values())[:MAX_SOURCES])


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
        return self._get().generate(
            system=system, prompt=prompt, schema=schema, max_output_tokens=max_output_tokens
        )

    def research(self, *, system: str, prompt: str) -> ResearchFindings:
        return self._get().research(system=system, prompt=prompt)

    def _get(self) -> LLMClient:
        if self._client is None:
            with self._init_lock:
                if self._client is None:
                    self._client = self._factory(self.settings)
        return self._client


def create_client(settings: LLMSettings) -> LLMClient:
    return LazyClient(settings, GeminiClient)
