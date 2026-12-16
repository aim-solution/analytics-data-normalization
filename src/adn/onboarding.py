"""Перший запуск: налаштувати доступ до LLM і впевнитись, що він працює (діалог з користувачем)."""

from __future__ import annotations

from pathlib import Path

import typer

from adn import doctor
from adn.doctor import Check, SetupError
from adn.settings import LLMSettings
from adn.ui import console, fail

MAX_ATTEMPTS = 3


def configure_llm(root: Path, provider: int | None = None) -> None:
    """Питає провайдера (1 — Vertex, 2 — Gemini) та облікові дані й записує їх у .env."""
    choice = provider
    if choice is None:
        console.print("\n[bold]Доступ до LLM[/]")
        console.print("  1. Vertex AI — проєкт Google Cloud (потрібен Google Cloud CLI, gcloud)")
        console.print(f"  2. Gemini API — ключ з Google AI Studio ({doctor.AI_STUDIO_URL})")
        console.print("[dim]Який варіант використовувати — за політикою вашої компанії.[/]")
        choice = _ask_number("Номер", default=1, limit=2)
    if choice == 1:
        project = typer.prompt("ID проєкту Google Cloud").strip()
        values = {"LLM_PROVIDER": "vertex", "GOOGLE_CLOUD_PROJECT": project}
    else:
        key = typer.prompt("Ключ Gemini API (введення не відображається)", hide_input=True).strip()
        values = {"LLM_PROVIDER": "gemini", "GEMINI_API_KEY": key}
    doctor.set_env_values(root / ".env", values)
    console.print("[green]Збережено в .env[/]")


def _ask_number(label: str, *, default: int, limit: int) -> int:
    while True:
        raw = typer.prompt(label, default=str(default)).strip()
        if raw.isdigit() and 1 <= int(raw) <= limit:
            return int(raw)
        console.print(f"[yellow]Введіть номер від 1 до {limit}.[/]")


def _vertex_login(root: Path) -> None:
    """Вхід у Google Cloud: запускає gcloud, якщо він є; інакше пояснює, що встановити."""
    gcloud = doctor.gcloud_path()
    if gcloud is None:
        console.print(
            "\n[yellow]Для Vertex AI потрібен вхід через Google Cloud CLI (gcloud), його не знайдено.[/]\n"
            f"  Встановіть: {doctor.GCLOUD_INSTALL_URL}\n"
            "  після встановлення запустіть `adn run` ще раз. Або скористайтеся ключем Gemini API."
        )
        if typer.confirm("Налаштувати Gemini API замість Vertex?", default=False):
            configure_llm(root, provider=2)
            return
        raise typer.Exit(1)
    console.print("\nПотрібен вхід у Google Cloud. Відкриється браузер — увійдіть робочим обліковим записом.")
    if not typer.confirm("Виконати вхід зараз?", default=True):
        console.print(f"Вхід можна виконати самостійно: {doctor.ADC_LOGIN}")
        raise typer.Exit(1)
    if not doctor.login_gcloud(gcloud):
        fail(f"Вхід не завершено. Спробуйте вручну: {doctor.ADC_LOGIN}")
        raise typer.Exit(1)


def show(check: Check) -> None:
    mark = "[green]✓[/]" if check.ok else "[red]✗[/]"
    console.print(f"{mark} {check.name}: {check.detail}")
    if not check.ok and check.fix:
        console.print(f"  [dim]Виправлення: {check.fix}[/]")


def ensure_ready(root: Path, *, online: bool = True) -> LLMSettings:
    """Доводить налаштування до робочого стану: дописує .env, допомагає з входом, перевіряє зв'язок.

    Виходить із кодом 1, якщо користувач відмовився виправляти або спроби вичерпано.
    """
    for _ in range(MAX_ATTEMPTS):
        try:
            settings = doctor.load_settings()
        except SetupError as exc:
            fail(str(exc))
            raise typer.Exit(1) from exc

        config = doctor.check_llm_config(settings)
        if not config.ok:
            console.print(f"[yellow]{config.detail}[/]")
            configure_llm(root)
            continue

        if settings.provider == "vertex" and not doctor.check_vertex_credentials().ok:
            _vertex_login(root)
            continue

        if not online:
            show(config)
            return settings

        with console.status("Перевіряю зв'язок з LLM…"):
            result = doctor.ping(settings)
        show(result)
        if result.ok:
            return settings
        if not typer.confirm("Змінити налаштування доступу?", default=True):
            raise typer.Exit(1)
        configure_llm(root)

    fail("Налаштувати доступ не вдалося. Перевірте .env та запустіть `adn doctor`.")
    raise typer.Exit(1)
