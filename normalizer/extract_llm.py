"""Крок 3, трек Б — LLM для того, що не закрив трек А.

Схема виводу обмежена enum'ом із таксономії проєкту, тож модель не може вигадати
неіснуючий суббренд. Якщо жоден варіант не підходить — зобов'язана повернути
new_entity з пропозицією.

Провайдери:
  none    — за замовчуванням: нічого не викликає, позначає фрагмент на перегляд
  vertex  — Gemini через Vertex AI (потрібні GOOGLE_CLOUD_PROJECT та ADC)
"""
import json, os, time

SCHEMA = {
    "type": "object",
    "properties": {
        "alias": {"type": "string"},
        "subbrand": {"type": "string"},
        "is_new_entity": {"type": "boolean"},
        "proposed_subbrand": {"type": "string"},
        "thickness_mm": {"type": "number"},
        "width_mm": {"type": "number"},
        "length_mm": {"type": "number"},
        "quantity": {"type": "number"},
        "quantity_unit": {"type": "string", "enum": ["pack", "roll", "pcs", "m2", "m3", "m"]},
        "density_kg_m3": {"type": "number"},
        "confidence": {"type": "number"},
    },
    "required": ["alias", "subbrand", "is_new_entity", "confidence"],
}

PROMPT = """Ти нормалізуєш товарні описи з митних декларацій.

Твоя відповідь — не розбір одного рядка, а ПРАВИЛО, яке далі застосується до всіх
рядків із таким самим позначенням товару.

alias — найкоротший фрагмент тексту, який однозначно ідентифікує цей товар
(марка/позначення так, як воно написане в описі). Це має бути ТОЧНА підстрока
наведеного фрагмента, без змін і без вигадування. Одне-два слова, не смак,
не вага і не артикул. Не бери загальні слова
(«плити», «мінеральна вата», «XPS»), бо вони трапляються в різних брендів.

subbrand ОБОВ'ЯЗКОВО має бути одним зі значень списку нижче. Якщо жодне не
підходить — subbrand="", is_new_entity=true і пропозиція в proposed_subbrand.

Допустимі суббренди:
{enum}

Фрагмент:
{fragment}
"""


class MockLLM:
    """Офлайн-провайдер для тестів циклу навчання.

    Відповіді беруться з CSV (MOCK_LLM_ANSWERS): needle,subbrand,alias[,proposed].
    Якщо needle трапляється у фрагменті — повертається це правило; порожній
    subbrand імітує відповідь «нова сутність» з пропозицією `proposed`.
    Ніякої моделі, лише перевірка механіки: дедуплікація, валідація кандидатів,
    відновлення пропозицій, перезапуск треку А.
    """
    name = "mock"

    def __init__(self):
        import csv
        from .env import get
        path = get("MOCK_LLM_ANSWERS")
        if not path or not os.path.exists(path):
            raise RuntimeError(
                "LLM_PROVIDER=mock, але MOCK_LLM_ANSWERS не вказує на наявний CSV "
                "(колонки: needle,subbrand,alias)")
        with open(path, encoding="utf-8") as f:
            self.rules = [r for r in csv.DictReader(f) if r.get("needle")]

    def extract_each(self, pairs):
        return [self.extract([f], enum)[0] for f, enum in pairs]

    def extract(self, fragments, subbrands):
        out = []
        for fr in fragments:
            up = fr.upper()
            hit = next((r for r in self.rules if r["needle"].upper() in up), None)
            if hit and not hit["subbrand"]:
                # рядок CSV без subbrand імітує відповідь «нова сутність»
                out.append({"alias": hit.get("alias", ""), "subbrand": "",
                            "is_new_entity": True,
                            "proposed_subbrand": hit.get("proposed", ""),
                            "confidence": 0.8})
                continue
            out.append({"alias": hit["alias"], "subbrand": hit["subbrand"],
                        "is_new_entity": False, "confidence": 0.9} if hit else
                       {"alias": "", "subbrand": "", "is_new_entity": True,
                        "proposed_subbrand": "", "confidence": 0.0})
        return out


class NoopLLM:
    name = "none"

    def extract_each(self, pairs):
        return [None] * len(pairs)

    def extract(self, fragments, subbrands):
        return [None] * len(fragments)

    def ping(self):
        return None


class VertexLLM:
    """Не тестовано в цій сесії — потребує облікових даних GCP.

    Конфігурація повністю з оточення (.env): GOOGLE_CLOUD_PROJECT,
    GOOGLE_CLOUD_LOCATION, VERTEX_MODEL, VERTEX_TEMPERATURE.
    Автентифікація — ADC середовища, без окремих змінних.
    """
    name = "vertex"

    def __init__(self, model=None, location=None, temperature=None):
        from .env import get, get_float
        self.project = get("GOOGLE_CLOUD_PROJECT")
        if not self.project:
            raise RuntimeError(
                "LLM_PROVIDER=vertex, але GOOGLE_CLOUD_PROJECT не задано. "
                "Заповніть .env (шаблон — .env.example) або запустіть з --llm none."
            )
        self.location = location or get("GOOGLE_CLOUD_LOCATION", "us-central1")
        # Глобальний ендпоінт живе без префікса регіону: aiplatform.googleapis.com,
        # а не global-aiplatform.googleapis.com — саме це давало 404.
        host = "aiplatform.googleapis.com" if self.location == "global" \
            else f"{self.location}-aiplatform.googleapis.com"
        self.endpoint = get("VERTEX_API_ENDPOINT", f"https://{host}")
        self.model = model or get("VERTEX_MODEL", "gemini-2.5-flash")
        self.temperature = temperature if temperature is not None else get_float("VERTEX_TEMPERATURE", 0.0)
        self.concurrency = int(get_float("VERTEX_CONCURRENCY", 8))
        self.timeout = get_float("VERTEX_TIMEOUT", 30.0)
        self.retries = int(get_float("VERTEX_RETRIES", 2))

    def _token(self):
        """Application Default Credentials середовища.

        Покриває gcloud ADC на робочій машині, сервісний акаунт і workload
        identity у хмарі — жодних шляхів до ключів у конфігу проєкту."""
        try:
            import google.auth
            import google.auth.transport.requests as gart
        except ImportError:
            import shutil, subprocess
            if not shutil.which("gcloud"):
                raise RuntimeError(
                    "Немає ні пакета google-auth, ні gcloud. Встановіть google-auth "
                    "(pip install google-auth) або зробіть облікові дані доступними "
                    "через gcloud auth application-default login."
                ) from None
            return subprocess.check_output(["gcloud", "auth", "print-access-token"], text=True).strip()
        try:
            creds, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"])
            creds.refresh(gart.Request())
            return creds.token
        except Exception as e:                      # noqa: BLE001
            raise RuntimeError(
                f"Не вдалося отримати облікові дані середовища (ADC): {e}"
            ) from e

    def extract_each(self, pairs):
        """pairs: [(фрагмент, свій список суббрендів)] — шорт-лист на кожен фрагмент."""
        return self._call([(f, e) for f, e in pairs])

    def extract(self, fragments, subbrands):
        return self._call([(f, subbrands) for f in fragments])

    def _call(self, pairs):
        import requests
        url = (f"{self.endpoint}/v1/projects/{self.project}/locations/{self.location}"
               f"/publishers/google/models/{self.model}:generateContent")
        try:                       # токен береться один раз на партію
            token = self._token()
        except RuntimeError as e:
            return [{"_error": str(e), "_fatal": True}] * len(pairs)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        def one(item):
            fr, subbrands = item
            enum = "\n".join(f"- {x}" for x in subbrands)
            body = {
                "contents": [{"role": "user",
                              "parts": [{"text": PROMPT.format(enum=enum, fragment=fr)}]}],
                "generationConfig": {"temperature": self.temperature,
                                     "responseMimeType": "application/json",
                                     "responseSchema": SCHEMA,
                                     # Інакше Flash може спалити бюджет на «думки»,
                                     # а не на коротке JSON-правило.
                                     "thinkingConfig": {"thinkingBudget": 256}},
            }
            for attempt in range(self.retries + 1):
                try:
                    r = requests.post(url, headers=headers, json=body, timeout=self.timeout)
                    r.raise_for_status()
                    txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                    return json.loads(txt)
                except (requests.Timeout, requests.ConnectionError) as e:
                    if attempt < self.retries:          # мережа буває — пробуємо ще раз
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    return {"_error": f"мережа: {type(e).__name__} після "
                                      f"{self.retries + 1} спроб (timeout={self.timeout:.0f}с)"}
                except requests.HTTPError as e:
                    code = e.response.status_code
                    if code >= 500 and attempt < self.retries:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    try:
                        detail = e.response.json().get("error", {}).get("message", "")[:300]
                    except Exception:                   # noqa: BLE001
                        detail = (e.response.text or "")[:300]
                    hint = ""
                    if code == 404:
                        hint = (f" | перевірте VERTEX_MODEL={self.model} та "
                                f"GOOGLE_CLOUD_LOCATION={self.location}")
                    elif code == 403:
                        hint = " | Vertex AI API увімкнено? є роль aiplatform.user?"
                    return {"_error": f"HTTP {code}: {detail}{hint}",
                            "_fatal": code in (401, 403, 404)}
                except Exception as e:                  # noqa: BLE001
                    return {"_error": str(e)}

        if self.concurrency > 1 and len(pairs) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=self.concurrency) as ex:
                return list(ex.map(one, pairs))
        return [one(x) for x in pairs]

    def ping(self):
        """Один тестовий виклик — щоб конфіг перевірявся до, а не після 100 запитів."""
        try:
            r = self.extract(["ТЕСТ: плити мінеральні 1000х600х50мм - 10 шт"], ["TEST"])[0]
        except Exception as e:                          # noqa: BLE001
            return str(e)
        return (None if r and not r.get("_error") else (r or {}).get("_error", "порожня відповідь"))


PROVIDERS = {"none": NoopLLM, "mock": MockLLM, "vertex": VertexLLM}


def get(provider, **kw):
    return PROVIDERS[provider](**kw)
