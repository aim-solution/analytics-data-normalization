"""Перевірки, без яких запуск не почнеться: папки, .env, доступ до LLM, вхід у Google Cloud.

Лише перевірки й запис `.env` — без діалогів (їх веде `onboarding`).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from adn.llm import LLMClient, create_client
from adn.settings import LLMSettings, load_llm_settings
from adn.workspace import DIRS

GCLOUD_INSTALL_URL = "https://cloud.google.com/sdk/docs/install"
AI_STUDIO_URL = "https://aistudio.google.com/apikey"
ADC_LOGIN = "gcloud auth application-default login"


class SetupError(Exception):
    """Налаштування не вдалося прочитати (людське пояснення)."""


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""
    relogin: bool = False  # вхід у Google Cloud є, але недійсний: допоможе повторний вхід


def load_settings() -> LLMSettings:
    """Налаштування з `.env` у поточній папці; зрозуміла помилка замість трасування pydantic."""
    try:
        return load_llm_settings()
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        raise SetupError(
            f"У .env є некоректне значення ({problems}). Виправте файл або запустіть `adn setup`."
        ) from exc


def check_workspace(root: Path) -> Check:
    missing = [d for d in DIRS if not (root / d).is_dir()]
    if missing:
        return Check("Робоча папка", False, f"немає: {', '.join(missing)}", "adn init")
    return Check("Робоча папка", True, str(root))


def check_llm_config(settings: LLMSettings) -> Check:
    if settings.provider == "gemini":
        if not settings.api_key:
            detail = "Gemini API: не задано GEMINI_API_KEY у .env"
            return Check("Налаштування LLM", False, detail, "adn setup")
        return Check("Налаштування LLM", True, f"Gemini API, модель {settings.model}")
    if not settings.project:
        detail = "Vertex AI: не задано GOOGLE_CLOUD_PROJECT у .env"
        return Check("Налаштування LLM", False, detail, "adn setup")
    detail = f"Vertex AI, проєкт {settings.project}, модель {settings.model}"
    return Check("Налаштування LLM", True, detail)


def adc_path() -> Path | None:
    """Де gcloud зберігає облікові дані застосунку (ADC) після `application-default login`."""
    explicit = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if explicit:
        return Path(explicit)
    config = os.environ.get("CLOUDSDK_CONFIG")
    if config:
        base = Path(config)
    elif os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if not appdata:
            return None
        base = Path(appdata) / "gcloud"
    else:
        base = Path.home() / ".config" / "gcloud"
    return base / "application_default_credentials.json"


def check_vertex_credentials() -> Check:
    path = adc_path()
    if path is not None and path.is_file():
        return Check("Вхід у Google Cloud", True, "облікові дані знайдено")
    return Check("Вхід у Google Cloud", False, "ви не увійшли в Google Cloud", ADC_LOGIN)


def gcloud_path() -> str | None:
    return shutil.which("gcloud")


def login_gcloud(
    gcloud: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run
) -> bool:
    """Вхід через браузер (`gcloud auth application-default login`); діалог іде в той самий термінал."""
    return run([gcloud, *ADC_LOGIN.split()[1:]], check=False).returncode == 0


class _Ping(BaseModel):
    ok: bool


AUTH_EXPIRED = (
    "reauthentication",
    "invalid_grant",
    "expired or revoked",
    "refresherror",
    "unauthenticated",
    "default credentials",
    "defaultcredentialserror",
)


def needs_relogin(text: str, settings: LLMSettings) -> bool:
    """Чи збій схожий на прострочений або відкликаний вхід у Google Cloud (лише для Vertex)."""
    low = text.lower()
    return settings.provider == "vertex" and any(marker in low for marker in AUTH_EXPIRED)


def explain_llm_error(text: str, settings: LLMSettings) -> str:
    """Зрозуміла причина й дія для типових збоїв LLM; інакше — текст помилки як є."""
    low = text.lower()
    if "api key not valid" in low or "api_key_invalid" in low:
        return f"Ключ GEMINI_API_KEY недійсний. Створіть новий ({AI_STUDIO_URL}) і виконайте `adn setup`."
    if needs_relogin(text, settings):
        return f"Вхід у Google Cloud недійсний або термін його дії минув. Виконайте: {ADC_LOGIN}"
    if "permission_denied" in low or "403" in low:
        if settings.provider == "vertex":
            return (
                f"Немає доступу до проєкту {settings.project}: потрібні роль «Vertex AI User» "
                "та увімкнений Vertex AI API. Зверніться до адміністратора проєкту."
            )
        return "Ключ не має доступу до моделі. Перевірте ключ у Google AI Studio."
    if "not_found" in low or "404" in low:
        return (
            f"Модель {settings.model} недоступна для цього проєкту чи регіону. "
            "Змініть VERTEX_MODEL або GOOGLE_CLOUD_LOCATION у .env."
        )
    if "resource_exhausted" in low or "429" in low or "quota" in low:
        return "Вичерпано квоту запитів. Зачекайте кілька хвилин і повторіть."
    network = ("getaddrinfo", "name or service not known", "connecterror", "timed out", "timeout")
    if any(m in low for m in network):
        return "Немає з'єднання з Google (мережа, VPN або проксі). Перевірте підключення."
    return text


PING_TIMEOUT_SEC = 25.0  # без цього «мовчазна» мережа (VPN, проксі) тримає старт понад хвилину


def ping(
    settings: LLMSettings,
    factory: Callable[[LLMSettings], LLMClient] = create_client,
    timeout: float = PING_TIMEOUT_SEC,
) -> Check:
    """Мінімальний запит (десятки токенів): збій ключа чи мережі видно одразу, а не посеред прогону."""
    name = "З'єднання з LLM"
    outcome: dict[str, BaseException | None] = {}

    def call() -> None:
        try:
            factory(settings).generate(
                system="Відповідай лише JSON.",
                prompt='Поверни {"ok": true}.',
                schema=_Ping,
                max_output_tokens=64,
            )
            outcome["error"] = None
        except BaseException as exc:  # SDK кидає власні типи; усі мають бути пояснені, а не обірвати старт
            outcome["error"] = exc

    worker = threading.Thread(target=call, daemon=True)  # daemon: завислий запит не тримає вихід
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        detail = f"Google не відповів за {timeout:.0f} с. Перевірте мережу, VPN або проксі й повторіть."
        return Check(name, False, detail)
    error = outcome.get("error")
    if error is not None:
        text = str(error)
        return Check(name, False, explain_llm_error(text, settings), relogin=needs_relogin(text, settings))
    return Check(name, True, f"відповідь отримано ({settings.model})")


def run_checks(
    root: Path,
    settings: LLMSettings,
    *,
    online: bool = True,
    factory: Callable[[LLMSettings], LLMClient] = create_client,
) -> list[Check]:
    checks = [check_workspace(root), check_llm_config(settings)]
    if checks[-1].ok and settings.provider == "vertex":
        checks.append(check_vertex_credentials())
    if online and all(c.ok for c in checks):
        checks.append(ping(settings, factory))
    return checks


def set_env_values(path: Path, updates: dict[str, str]) -> None:
    """Змінює або додає значення в .env, не чіпаючи решту файлу (коментарі, інші змінні)."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for key, value in updates.items():
        new = f"{key}={value}"
        active = re.compile(rf"^\s*{re.escape(key)}\s*=")
        commented = re.compile(rf"^\s*#\s*{re.escape(key)}\s*=")
        for pattern in (active, commented):
            index = next((i for i, line in enumerate(lines) if pattern.match(line)), None)
            if index is not None:
                lines[index] = new
                break
        else:
            lines.append(new)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
