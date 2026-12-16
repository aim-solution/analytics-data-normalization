"""Перевірки налаштування: .env, вхід у Google Cloud, зв'язок з LLM, діалог першого запуску."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from adn import cli, doctor, onboarding
from adn.doctor import Check, SetupError
from adn.settings import LLMSettings
from adn.tables import TableError, write_table
from adn.workspace import init_workspace

runner = CliRunner()


@pytest.fixture(autouse=True)
def clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Порожня папка без .env і без змінних LLM у середовищі."""
    for name in (
        "LLM_PROVIDER",
        "GOOGLE_CLOUD_PROJECT",
        "GEMINI_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "CLOUDSDK_CONFIG",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def settings(**values: object) -> LLMSettings:
    return LLMSettings(_env_file=None, **values)  # type: ignore[call-arg]


# ── .env ──────────────────────────────────────────────────────────────────────────────────


def test_set_env_values_replaces_uncomments_and_appends_keeping_the_rest(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "# коментар про провайдера\nLLM_PROVIDER=vertex\nGOOGLE_CLOUD_PROJECT=\n"
        "# GEMINI_API_KEY=\nVERTEX_MODEL=x\n",
        encoding="utf-8",
    )
    doctor.set_env_values(
        env, {"LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "k1", "LLM_THINKING_BUDGET": "0"}
    )
    assert env.read_text(encoding="utf-8").splitlines() == [
        "# коментар про провайдера",
        "LLM_PROVIDER=gemini",
        "GOOGLE_CLOUD_PROJECT=",
        "GEMINI_API_KEY=k1",
        "VERTEX_MODEL=x",
        "LLM_THINKING_BUDGET=0",
    ]


def test_set_env_values_creates_missing_file(tmp_path: Path) -> None:
    doctor.set_env_values(tmp_path / ".env", {"GOOGLE_CLOUD_PROJECT": "p"})
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "GOOGLE_CLOUD_PROJECT=p\n"


def test_cyrillic_env_template_is_readable_as_settings(clean_env: Path) -> None:
    init_workspace(clean_env)
    assert doctor.load_settings().provider == "vertex"  # .env зі шаблону (кирилиця) читається


def test_invalid_env_value_gives_human_error(clean_env: Path) -> None:
    (clean_env / ".env").write_text("LLM_PROVIDER=openai\n", encoding="utf-8")
    with pytest.raises(SetupError, match=r"\.env"):
        doctor.load_settings()


# ── перевірки ─────────────────────────────────────────────────────────────────────────────


def test_workspace_check_lists_missing_folders(clean_env: Path) -> None:
    check = doctor.check_workspace(clean_env)
    assert not check.ok and "data/input" in check.detail and check.fix == "adn init"
    init_workspace(clean_env, full=False)
    assert doctor.check_workspace(clean_env).ok


def test_llm_config_requires_provider_specific_value() -> None:
    assert not doctor.check_llm_config(settings(provider="vertex")).ok
    assert doctor.check_llm_config(settings(provider="vertex", project="p")).ok
    assert not doctor.check_llm_config(settings(provider="gemini")).ok
    assert doctor.check_llm_config(settings(provider="gemini", api_key="k")).ok


def test_vertex_credentials_found_by_default_path_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path / "gc"))
    assert not doctor.check_vertex_credentials().ok
    (tmp_path / "gc").mkdir()
    (tmp_path / "gc" / "application_default_credentials.json").write_text("{}")
    assert doctor.check_vertex_credentials().ok

    key = tmp_path / "sa.json"
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))
    assert not doctor.check_vertex_credentials().ok  # файла за змінною немає
    key.write_text("{}")
    assert doctor.check_vertex_credentials().ok


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("400 INVALID_ARGUMENT. API key not valid. Please pass a valid API key.", "недійсний"),
        ("DefaultCredentialsError: default credentials not found", "gcloud auth application-default login"),
        ("403 PERMISSION_DENIED: caller does not have permission", "Vertex AI User"),
        ("404 NOT_FOUND: models/foo is not found", "VERTEX_MODEL"),
        ("429 RESOURCE_EXHAUSTED", "квоту"),
        ("ConnectError: [Errno 8] nodename nor servname (getaddrinfo)", "з'єднання"),
        ("щось зовсім інше", "щось зовсім інше"),
    ],
)
def test_llm_errors_are_explained(raw: str, expected: str) -> None:
    assert expected in doctor.explain_llm_error(raw, settings(provider="vertex", project="p"))


@pytest.mark.parametrize(
    "raw",
    [
        "google.auth.exceptions.RefreshError: ('invalid_grant: Token has been expired or revoked.')",
        "Reauthentication is needed. Please run `gcloud auth application-default login`",
        "401 UNAUTHENTICATED. Request had invalid authentication credentials.",
    ],
)
def test_expired_vertex_login_is_recognised_and_explained(raw: str) -> None:
    vertex = settings(provider="vertex", project="p")
    assert doctor.needs_relogin(raw, vertex)
    assert doctor.ADC_LOGIN in doctor.explain_llm_error(raw, vertex)
    assert not doctor.needs_relogin(raw, settings(provider="gemini", api_key="k"))  # у Gemini входу немає
    assert not doctor.needs_relogin("429 RESOURCE_EXHAUSTED", vertex)


def test_ping_gives_up_when_the_network_does_not_answer() -> None:
    import threading

    release = threading.Event()

    class Hanging:
        def generate(self, **kwargs: object) -> str:
            release.wait(5)  # «мовчазна» мережа: відповіді немає
            return ""

    try:
        result = doctor.ping(settings(provider="vertex", project="p"), lambda s: Hanging(), timeout=0.2)
    finally:
        release.set()
    assert not result.ok and "не відповів" in result.detail and not result.relogin


def test_ping_reports_success_and_explained_failure() -> None:
    class Ok:
        def generate(self, **kwargs: object) -> str:
            return '{"ok": true}'

    class Broken:
        def generate(self, **kwargs: object) -> str:
            raise RuntimeError("API key not valid")

    cfg = settings(provider="gemini", api_key="k")
    assert doctor.ping(cfg, lambda s: Ok()).ok  # type: ignore[arg-type,return-value]
    failed = doctor.ping(cfg, lambda s: Broken())  # type: ignore[arg-type,return-value]
    assert not failed.ok and "недійсний" in failed.detail


def test_run_checks_skips_live_ping_when_config_is_incomplete(clean_env: Path) -> None:
    init_workspace(clean_env, full=False)

    def boom(s: LLMSettings) -> object:
        raise AssertionError("не мало викликатись")

    checks = doctor.run_checks(clean_env, settings(provider="gemini"), factory=boom)  # type: ignore[arg-type]
    assert [c.ok for c in checks] == [True, False]


# ── діалог першого запуску ────────────────────────────────────────────────────────────────


def ok_ping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "ping", lambda s, factory=None: Check("З'єднання з LLM", True, "ok"))


def test_ensure_ready_asks_for_missing_key_then_verifies(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    init_workspace(clean_env, full=False)
    ok_ping(monkeypatch)
    monkeypatch.setattr(typer, "prompt", _scripted(["2", "secret-key"]))
    ready = onboarding.ensure_ready(clean_env)
    assert ready.provider == "gemini" and ready.api_key == "secret-key"
    env = (clean_env / ".env").read_text(encoding="utf-8")
    assert "LLM_PROVIDER=gemini" in env and "GEMINI_API_KEY=secret-key" in env


def _scripted(answers: list[str]):
    queue = list(answers)

    def prompt(*args: object, **kwargs: object) -> str:
        return queue.pop(0)

    return prompt


def test_vertex_without_gcloud_explains_what_to_install(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    init_workspace(clean_env, full=False)
    doctor.set_env_values(clean_env / ".env", {"LLM_PROVIDER": "vertex", "GOOGLE_CLOUD_PROJECT": "p"})
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(clean_env / "none"))
    monkeypatch.setattr(doctor, "gcloud_path", lambda: None)
    monkeypatch.setattr(typer, "confirm", lambda *a, **k: False)
    with pytest.raises(typer.Exit) as exit_info:
        onboarding.ensure_ready(clean_env)
    assert exit_info.value.exit_code == 1
    assert doctor.GCLOUD_INSTALL_URL in " ".join(capsys.readouterr().out.split())


def test_vertex_login_runs_gcloud_and_continues(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    init_workspace(clean_env, full=False)
    doctor.set_env_values(clean_env / ".env", {"LLM_PROVIDER": "vertex", "GOOGLE_CLOUD_PROJECT": "p"})
    config_dir = clean_env / "gcloud"
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(config_dir))
    monkeypatch.setattr(doctor, "gcloud_path", lambda: "/usr/bin/gcloud")

    def fake_login(gcloud: str) -> bool:
        config_dir.mkdir()
        (config_dir / "application_default_credentials.json").write_text("{}")
        return True

    monkeypatch.setattr(doctor, "login_gcloud", fake_login)
    monkeypatch.setattr(typer, "confirm", lambda *a, **k: True)
    ok_ping(monkeypatch)
    assert onboarding.ensure_ready(clean_env).project == "p"


def _expired_vertex(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Vertex із файлом облікових даних, який модель відхиляє як прострочений; повертає журнал дій."""
    init_workspace(clean_env, full=False)
    doctor.set_env_values(clean_env / ".env", {"LLM_PROVIDER": "vertex", "GOOGLE_CLOUD_PROJECT": "p"})
    config_dir = clean_env / "gcloud"
    config_dir.mkdir()
    (config_dir / "application_default_credentials.json").write_text("{}")
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(config_dir))
    monkeypatch.setattr(doctor, "gcloud_path", lambda: "/usr/bin/gcloud")
    log: list[str] = []
    state = {"fresh": False}

    def login(gcloud: str) -> bool:
        log.append("login")
        state["fresh"] = True
        return True

    def ping(s: LLMSettings, factory: object = None) -> Check:
        log.append("ping")
        if state["fresh"]:
            return Check("З'єднання з LLM", True, "ok")
        raw = "RefreshError: invalid_grant: Token has been expired or revoked."
        return Check("З'єднання з LLM", False, doctor.explain_llm_error(raw, s), relogin=True)

    monkeypatch.setattr(doctor, "login_gcloud", login)
    monkeypatch.setattr(doctor, "ping", ping)
    return log


def test_expired_login_offers_relogin_and_then_succeeds(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    log = _expired_vertex(clean_env, monkeypatch)
    asked: list[str] = []
    monkeypatch.setattr(typer, "confirm", lambda text, **k: asked.append(text) or True)
    assert onboarding.ensure_ready(clean_env).project == "p"
    assert log == ["ping", "login", "ping"]  # перевірка → повторний вхід → перевірка знову
    assert any("Повторити вхід" in text for text in asked)


def test_expired_login_can_be_declined_with_manual_command(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    log = _expired_vertex(clean_env, monkeypatch)
    monkeypatch.setattr(typer, "confirm", lambda *a, **k: False)
    with pytest.raises(typer.Exit) as exit_info:
        onboarding.ensure_ready(clean_env)
    assert exit_info.value.exit_code == 1 and log == ["ping"]  # без згоди gcloud не запускається
    assert doctor.ADC_LOGIN in " ".join(capsys.readouterr().out.split())


def test_expired_login_without_gcloud_points_to_install(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = _expired_vertex(clean_env, monkeypatch)
    monkeypatch.setattr(doctor, "gcloud_path", lambda: None)
    monkeypatch.setattr(typer, "confirm", lambda *a, **k: False)  # від Gemini теж відмовляємось
    with pytest.raises(typer.Exit):
        onboarding.ensure_ready(clean_env)
    assert log == ["ping"]


def test_relogin_is_offered_once_then_failure_is_explained(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = _expired_vertex(clean_env, monkeypatch)
    # вхід «успішний», але ping далі падає: браузер не відкривається повторно
    monkeypatch.setattr(doctor, "login_gcloud", lambda g: log.append("login") or True)
    asked: list[str] = []

    def confirm(text: str, **k: object) -> bool:
        asked.append(text)
        return "Повторити вхід" in text  # на «Змінити налаштування доступу?» відповідаємо «ні»

    monkeypatch.setattr(typer, "confirm", confirm)
    with pytest.raises(typer.Exit):
        onboarding.ensure_ready(clean_env)
    assert log.count("login") == 1
    assert any("Змінити налаштування" in text for text in asked)


def test_failed_login_stops_with_manual_command(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    init_workspace(clean_env, full=False)
    doctor.set_env_values(clean_env / ".env", {"LLM_PROVIDER": "vertex", "GOOGLE_CLOUD_PROJECT": "p"})
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(clean_env / "none"))
    monkeypatch.setattr(doctor, "gcloud_path", lambda: "/usr/bin/gcloud")
    monkeypatch.setattr(doctor, "login_gcloud", lambda g: False)
    monkeypatch.setattr(typer, "confirm", lambda *a, **k: True)
    with pytest.raises(typer.Exit):
        onboarding.ensure_ready(clean_env)
    assert doctor.ADC_LOGIN in " ".join(capsys.readouterr().err.split())  # Rich переносить рядки


def test_failed_ping_can_be_declined(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    init_workspace(clean_env, full=False)
    doctor.set_env_values(clean_env / ".env", {"LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "bad"})
    monkeypatch.setattr(doctor, "ping", lambda s, factory=None: Check("З'єднання з LLM", False, "недійсний"))
    monkeypatch.setattr(typer, "confirm", lambda *a, **k: False)
    with pytest.raises(typer.Exit) as exit_info:
        onboarding.ensure_ready(clean_env)
    assert exit_info.value.exit_code == 1


def test_ping_failure_then_new_key_succeeds(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    init_workspace(clean_env, full=False)
    doctor.set_env_values(clean_env / ".env", {"LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "bad"})
    calls: list[str | None] = []

    def ping(s: LLMSettings, factory: object = None) -> Check:
        calls.append(s.api_key)
        return Check("З'єднання з LLM", s.api_key == "good", "x")

    monkeypatch.setattr(doctor, "ping", ping)
    monkeypatch.setattr(typer, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(typer, "prompt", _scripted(["2", "good"]))
    assert onboarding.ensure_ready(clean_env).api_key == "good"
    assert calls == ["bad", "good"]


# ── команди ───────────────────────────────────────────────────────────────────────────────


def test_doctor_command_reports_and_sets_exit_code(clean_env: Path) -> None:
    init_workspace(clean_env, full=False)
    bad = runner.invoke(cli.app, ["doctor", "--offline"])
    assert bad.exit_code == 1 and "GOOGLE_CLOUD_PROJECT" in bad.output
    doctor.set_env_values(clean_env / ".env", {"LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "k"})
    good = runner.invoke(cli.app, ["doctor", "--offline"])
    assert good.exit_code == 0 and "Усе готово" in good.output


def test_check_config_command(tmp_path: Path) -> None:
    good = tmp_path / "ok.yaml"
    good.write_text(
        'name: М\ndescription: коротко\nfields:\n  "a": "підказка"\n  "b": [x, y]\n'
        '  "c":\n    type: measure\n    hint: "мм"\n',
        encoding="utf-8",
    )
    result = runner.invoke(cli.app, ["check-config", str(good)])
    assert result.exit_code == 0
    assert "вільний текст" in result.output and "перелік із 2 значень" in result.output
    assert "вимір" in result.output and "Опис короткий" in result.output

    derived = tmp_path / "derived.yaml"
    derived.write_text(
        'name: М\ndescription: д\nfields:\n  "розміри": "мм"\n'
        '  "товщина":\n    type: measure\n    from: розміри\n    hint: "в мм, «50 мм»"\n',
        encoding="utf-8",
    )
    shown = runner.invoke(cli.app, ["check-config", str(derived)])
    assert shown.exit_code == 0 and "похідна від «розміри»" in shown.output

    bad = tmp_path / "bad.yaml"
    bad.write_text("name: М\ndescription: д\nfields:\n  include: x\n", encoding="utf-8")
    failed = runner.invoke(cli.app, ["check-config", str(bad)])
    assert failed.exit_code == 1 and "зарезервована" in failed.output


# ── файли, відкриті в Excel ──────────────────────────────────────────────────────────────


def test_write_to_locked_file_explains_excel(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import polars as pl

    def locked(src: str, dst: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "replace", locked)
    with pytest.raises(TableError, match="Excel"):
        write_table(pl.DataFrame({"a": [1]}), clean_env / "out.xlsx")
