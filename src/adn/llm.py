"""LLM лише на представниках кластерів. Відповідь перевіряється проти values."""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Any

from adn.env import get, get_float
from adn.market import Field

PROMPT = """Ти розбираєш товарний опис. Поверни JSON з полями, які просять.
Не вигадуй значень поза списком. Якщо невпевнений — порожній рядок.

Опис:
{fragment}

Поля:
{spec}
"""

BATCH_PROMPT = """Ти розбираєш товарні описи.
Для кожного елемента зі списку зі своїм id заповни відповідні поля.
Поверни виключно JSON масив об'єктів:
[
  {{"id": 0, "fields": {{<поле>: <значення>}}}},
  {{"id": 1, "fields": {{<поле>: <значення>}}}}
]
Не вигадуй значень поза списком. Якщо невпевнений — порожній рядок.

Елементи:
{elements}
"""


@dataclass
class UsageTracker:
    requests: int = 0
    prompt_tokens: int = 0
    candidates_tokens: int = 0
    total_tokens: int = 0
    duration_sec: float = 0.0

    def add(self, prompt_tokens: int, candidates_tokens: int, duration_sec: float = 0.0) -> None:
        self.requests += 1
        self.prompt_tokens += max(0, int(prompt_tokens))
        self.candidates_tokens += max(0, int(candidates_tokens))
        self.total_tokens += max(0, int(prompt_tokens + candidates_tokens))
        self.duration_sec += max(0.0, float(duration_sec))

    def summary(self) -> str:
        if self.requests == 0:
            return "не використовувався"
        parts = [
            f"{self.requests} викликів",
            f"вхід: {self.prompt_tokens:,} токенів",
            f"вихід: {self.candidates_tokens:,} токенів",
            f"разом: {self.total_tokens:,} токенів",
            f"{self.duration_sec:.1f}с",
        ]
        price_in = get_float("VERTEX_PRICE_INPUT_1M", 0.0) or get_float("LLM_PRICE_INPUT_1M", 0.0)
        price_out = get_float("VERTEX_PRICE_OUTPUT_1M", 0.0) or get_float("LLM_PRICE_OUTPUT_1M", 0.0)
        if price_in > 0 or price_out > 0:
            cost = (self.prompt_tokens * price_in + self.candidates_tokens * price_out) / 1_000_000
            parts.append(f"~${cost:.4f}")
        return " | ".join(parts)


def estimate_tokens(text: str) -> int:
    """Швидка офлайн-оцінка кількості токенів для тексту (кирилиця/латиниця)."""
    if not text:
        return 0
    words = len(text.split())
    by_words = int(words * 1.35)
    by_chars = int(len(text) / 3.2)
    return max(1, max(by_words, by_chars))


def estimate_fill_tokens(items: list[tuple[str, list[Field]]], batch_size: int = 15) -> tuple[int, int, int]:
    """Повертає (prompt_tokens, candidate_tokens, estimated_calls) для fill()."""
    if not items:
        return 0, 0, 0
    total_prompt = 0
    total_cand = 0
    for frag, fields in items:
        p = PROMPT.format(fragment=frag, spec=_spec(fields))
        total_prompt += estimate_tokens(p)
        total_cand += max(20, len(fields) * 12)
    calls = max(1, (len(items) + batch_size - 1) // batch_size)
    return total_prompt, total_cand, calls


def estimate_cost(prompt_tokens: int, candidates_tokens: int) -> float:
    price_in = get_float("VERTEX_PRICE_INPUT_1M", 0.0) or get_float("LLM_PRICE_INPUT_1M", 0.0)
    price_out = get_float("VERTEX_PRICE_OUTPUT_1M", 0.0) or get_float("LLM_PRICE_OUTPUT_1M", 0.0)
    if price_in > 0 or price_out > 0:
        return (prompt_tokens * price_in + candidates_tokens * price_out) / 1_000_000
    return 0.0


def _spec(fields: list[Field]) -> str:
    lines = []
    for f in fields:
        if f.kind == "brand":
            allowed = ", ".join(f.known) if f.known else "вільна назва бренду з тексту"
            lines.append(f"- {f.name}: бренд. Обери зі списку: {allowed}. Інакше порожньо.")
        elif f.values:
            lines.append(f"- {f.name}: одне зі значень {f.values} або порожньо.")
        else:
            lines.append(f"- {f.name}: короткий текст з опису або порожньо.")
    return "\n".join(lines)


def _schema(fields: list[Field]) -> dict:
    props = {f.name: {"type": "string"} for f in fields}
    return {"type": "object", "properties": props}


def validate_llm(raw: dict | None, fields: list[Field]) -> dict[str, Any]:
    """Лишає лише дозволені значення. Решта відкидається."""
    if not raw or not isinstance(raw, dict) or raw.get("_error"):
        return {}
    out = {}
    for f in fields:
        val = raw.get(f.name)
        if val is None:
            continue
        if isinstance(val, str):
            val = val.strip()
        if val in ("", None, "null", "None"):
            continue
        if f.values:
            allowed = {str(v).casefold(): v for v in f.values}
            hit = allowed.get(str(val).casefold())
            if hit is None:
                continue
            out[f.name] = hit
            continue
        if f.kind == "brand" and f.known:
            allowed = {str(v).casefold(): v for v in f.known}
            hit = allowed.get(str(val).casefold())
            if hit is None:
                continue
            out[f.name] = hit
            continue
        out[f.name] = val
    return out


class NoopLLM:
    name = "none"

    def __init__(self):
        self.tracker = UsageTracker()

    def fill(self, items: list[tuple[str, list[Field]]]) -> list[dict]:
        return [{} for _ in items]

    def generate_json(self, prompt: str) -> dict | None:
        return None


class MockLLM:
    """Для тестів: needle у тексті → словник полів (MOCK_LLM_ANSWERS jsonl)."""
    name = "mock"

    def __init__(self, rules: list[dict] | None = None, responses: dict | None = None):
        self.tracker = UsageTracker()
        self.responses = responses or {}
        if rules is not None:
            self.rules = rules
            return
        path = get("MOCK_LLM_ANSWERS")
        self.rules = []
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.rules = [json.loads(line) for line in f if line.strip()]

    def fill(self, items: list[tuple[str, list[Field]]]) -> list[dict]:
        p_tok, c_tok, _ = estimate_fill_tokens(items)
        self.tracker.add(p_tok, c_tok, 0.002)
        out = []
        for fragment, fields in items:
            hit = next((r for r in self.rules if r.get("needle") and r["needle"] in fragment), {})
            out.append(validate_llm(hit.get("fields") or hit, fields))
        return out

    def generate_json(self, prompt: str) -> dict | None:
        p_tok = estimate_tokens(prompt)
        self.tracker.add(p_tok, 40, 0.002)
        for k, v in self.responses.items():
            if k in prompt:
                return v
        return self.responses.get("_default")


class VertexLLM:
    name = "vertex"

    def __init__(self, model=None, location=None, temperature=None):
        self.tracker = UsageTracker()
        self.project = get("GOOGLE_CLOUD_PROJECT")
        if not self.project:
            raise RuntimeError(
                "LLM_PROVIDER=vertex, але GOOGLE_CLOUD_PROJECT не задано. "
                "Заповніть .env."
            )
        self.location = location or get("GOOGLE_CLOUD_LOCATION", "us-central1")
        host = "aiplatform.googleapis.com" if self.location == "global" \
            else f"{self.location}-aiplatform.googleapis.com"
        self.endpoint = get("VERTEX_API_ENDPOINT", f"https://{host}")
        self.model = model or get("VERTEX_MODEL", "gemini-2.5-flash")
        self.temperature = temperature if temperature is not None else get_float("VERTEX_TEMPERATURE", 0.0)
        self.concurrency = int(get_float("VERTEX_CONCURRENCY", 8))
        self.timeout = get_float("VERTEX_TIMEOUT", 30.0)
        self.retries = int(get_float("VERTEX_RETRIES", 2))

    def _token(self):
        try:
            import google.auth
            import google.auth.transport.requests as gart
        except ImportError:
            import shutil
            import subprocess
            if not shutil.which("gcloud"):
                raise RuntimeError(
                    "Немає ні пакета google-auth, ні gcloud."
                ) from None
            return subprocess.check_output(
                ["gcloud", "auth", "print-access-token"], text=True).strip()
        try:
            creds, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"])
            creds.refresh(gart.Request())
            return creds.token
        except Exception as e:
            raise RuntimeError(f"Не вдалося отримати облікові дані (ADC): {e}") from e

    def fill(self, items: list[tuple[str, list[Field]]]) -> list[dict]:
        import requests
        url = (f"{self.endpoint}/v1/projects/{self.project}/locations/{self.location}"
               f"/publishers/google/models/{self.model}:generateContent")
        try:
            token = self._token()
        except RuntimeError as e:
            return [{"_error": str(e)} for _ in items]
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

        def one(item):
            fragment, fields = item
            body = {
                "contents": [{"role": "user", "parts": [
                    {"text": PROMPT.format(fragment=fragment, spec=_spec(fields))}]}],
                "generationConfig": {
                    "temperature": self.temperature,
                    "responseMimeType": "application/json",
                    "responseSchema": _schema(fields),
                    "thinkingConfig": {"thinkingBudget": 256},
                },
            }
            t0 = time.perf_counter()
            for attempt in range(self.retries + 1):
                try:
                    r = requests.post(url, headers=headers, json=body, timeout=self.timeout)
                    r.raise_for_status()
                    res_json = r.json()
                    dt = time.perf_counter() - t0
                    usage = res_json.get("usageMetadata", {})
                    p_tok = usage.get("promptTokenCount") or estimate_tokens(body["contents"][0]["parts"][0]["text"])
                    c_tok = usage.get("candidatesTokenCount") or 30
                    self.tracker.add(p_tok, c_tok, dt)
                    txt = res_json["candidates"][0]["content"]["parts"][0]["text"]
                    return validate_llm(json.loads(txt), fields)
                except (requests.Timeout, requests.ConnectionError):
                    if attempt < self.retries:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    return {}
                except requests.HTTPError as exc:
                    if exc.response is not None and exc.response.status_code >= 500 and attempt < self.retries:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    return {}
                except Exception:  # noqa: BLE001
                    return {}
            return {}

        def one_batch(chunk: list[tuple[str, list[Field]]]) -> list[dict]:
            """Оптимізований пакетний виклик для групи до 15 описів."""
            if len(chunk) == 1:
                return [one(chunk[0])]
            elements = []
            for i, (fragment, fields) in enumerate(chunk):
                elements.append(f"id={i}\nОпис: {fragment}\nПоля:\n{_spec(fields)}")
            prompt = BATCH_PROMPT.format(elements="\n---\n".join(elements))
            body = {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": self.temperature,
                    "responseMimeType": "application/json",
                },
            }
            t0 = time.perf_counter()
            for attempt in range(self.retries + 1):
                try:
                    r = requests.post(url, headers=headers, json=body, timeout=self.timeout)
                    r.raise_for_status()
                    res_json = r.json()
                    dt = time.perf_counter() - t0
                    usage = res_json.get("usageMetadata", {})
                    p_tok = usage.get("promptTokenCount") or estimate_tokens(prompt)
                    c_tok = usage.get("candidatesTokenCount") or (len(chunk) * 25)
                    self.tracker.add(p_tok, c_tok, dt)
                    txt = res_json["candidates"][0]["content"]["parts"][0]["text"]
                    data = json.loads(txt)
                    item_map: dict[int, dict] = {}
                    if isinstance(data, list):
                        for entry in data:
                            if isinstance(entry, dict) and "id" in entry:
                                item_map[int(entry["id"])] = entry.get("fields") or {}
                    elif isinstance(data, dict):
                        cand_list = data.get("items") or data.get("elements")
                        if isinstance(cand_list, list):
                            for entry in cand_list:
                                if isinstance(entry, dict) and "id" in entry:
                                    item_map[int(entry["id"])] = entry.get("fields") or {}
                        else:
                            for k, v in data.items():
                                if str(k).isdigit() and isinstance(v, dict):
                                    item_map[int(k)] = v.get("fields") if "fields" in v else v
                    res_chunk = []
                    for i, (_frag, flds) in enumerate(chunk):
                        raw_val = item_map.get(i) or {}
                        res_chunk.append(validate_llm(raw_val, flds))
                    return res_chunk
                except (requests.Timeout, requests.ConnectionError):
                    if attempt < self.retries:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    break
                except requests.HTTPError as exc:
                    if exc.response is not None and exc.response.status_code >= 500 and attempt < self.retries:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    break
                except Exception:  # noqa: BLE001
                    break
            # Fallback на індивідуальні запити, якщо пакет не пройшов
            return [one(x) for x in chunk]

        batch_size = 15
        chunks = [items[i:i + batch_size] for i in range(0, len(items), batch_size)]
        if self.concurrency > 1 and len(chunks) > 1:
            from concurrent.futures import ThreadPoolExecutor
            workers = min(self.concurrency, len(chunks))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                chunk_results = list(ex.map(one_batch, chunks))
            flattened = []
            for cr in chunk_results:
                flattened.extend(cr)
            return flattened

        flattened = []
        for ch in chunks:
            flattened.extend(one_batch(ch))
        return flattened

    def generate_json(self, prompt: str) -> dict | None:
        import requests

        url = (
            f"{self.endpoint}/v1/projects/{self.project}/locations/{self.location}"
            f"/publishers/google/models/{self.model}:generateContent"
        )
        try:
            token = self._token()
        except RuntimeError:
            return None
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": self.temperature,
                "responseMimeType": "application/json",
            },
        }
        t0 = time.perf_counter()
        for attempt in range(self.retries + 1):
            try:
                r = requests.post(url, headers=headers, json=body, timeout=self.timeout)
                r.raise_for_status()
                res_json = r.json()
                dt = time.perf_counter() - t0
                usage = res_json.get("usageMetadata", {})
                p_tok = usage.get("promptTokenCount") or estimate_tokens(prompt)
                c_tok = usage.get("candidatesTokenCount") or 40
                self.tracker.add(p_tok, c_tok, dt)
                txt = res_json["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(txt)
            except (requests.Timeout, requests.ConnectionError):
                if attempt < self.retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                return None
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code >= 500 and attempt < self.retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                return None
            except Exception:  # noqa: BLE001
                return None
        return None


def get_llm(provider: str | None = None):
    name = (provider or get("LLM_PROVIDER", "none") or "none").strip().lower()
    if name in {"none", "", "off"}:
        return NoopLLM()
    if name == "mock":
        return MockLLM()
    if name == "vertex":
        try:
            import requests  # noqa: F401
        except ImportError:
            raise RuntimeError(
                "LLM_PROVIDER=vertex, але пакет requests не встановлено. "
                "Перевстановіть пакет: pip install -e ."
            ) from None
        return VertexLLM()
    raise RuntimeError(f"невідомий LLM_PROVIDER={name!r}")
