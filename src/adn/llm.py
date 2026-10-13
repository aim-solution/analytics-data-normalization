"""LLM лише на представниках кластерів. Відповідь перевіряється проти values."""
from __future__ import annotations

import json
import os
import time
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

    def fill(self, items: list[tuple[str, list[Field]]]) -> list[dict]:
        return [{} for _ in items]

    def generate_json(self, prompt: str) -> dict | None:
        return None


class MockLLM:
    """Для тестів: needle у тексті → словник полів (MOCK_LLM_ANSWERS jsonl)."""
    name = "mock"

    def __init__(self, rules: list[dict] | None = None, responses: dict | None = None):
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
        out = []
        for fragment, fields in items:
            hit = next((r for r in self.rules if r.get("needle") and r["needle"] in fragment), {})
            out.append(validate_llm(hit.get("fields") or hit, fields))
        return out

    def generate_json(self, prompt: str) -> dict | None:
        for k, v in self.responses.items():
            if k in prompt:
                return v
        return self.responses.get("_default")


class VertexLLM:
    name = "vertex"

    def __init__(self, model=None, location=None, temperature=None):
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
            for attempt in range(self.retries + 1):
                try:
                    r = requests.post(url, headers=headers, json=body, timeout=self.timeout)
                    r.raise_for_status()
                    txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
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

        if self.concurrency > 1 and len(items) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=self.concurrency) as ex:
                return list(ex.map(one, items))
        return [one(x) for x in items]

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
        for attempt in range(self.retries + 1):
            try:
                r = requests.post(url, headers=headers, json=body, timeout=self.timeout)
                r.raise_for_status()
                txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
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
