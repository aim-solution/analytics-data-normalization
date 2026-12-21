"""Перший запуск: налаштувати доступ до LLM і впевнитись, що він працює (діалог з користувачем)."""

from __future__ import annotations

from pathlib import Path

import typer

from adn import dialogs, doctor
from adn.dialogs import Option
from adn.doctor import Check, SetupError
from adn.settings import LLMSettings
from adn.ui import console, fail

MAX_ATTEMPTS = 3


def configure_llm(root: Path, provider: int | None = None) -> None:
    """Питає провайдера (1 — Vertex, 2 — Gemini) та облікові дані й записує їх у .env."""
    choice = provider
    if choice is None:
        choice = 1 + dialogs.select(
            "Доступ до LLM",
            [
                Option("Vertex AI", "проєкт Google Cloud; потрібен Google Cloud CLI (gcloud)"),
                Option("Gemini API", f"ключ з Google AI Studio: {doctor.AI_STUDIO_URL}"),
            ],
            note="Який варіант використовувати — за політикою вашої компанії.",
        )
    if choice == 1:
        project = dialogs.ask(
            "ID проєкту Google Cloud",
            validate=lambda v: None if v else "Введіть ID проєкту.",
        )
        values = {"LLM_PROVIDER": "vertex", "GOOGLE_CLOUD_PROJECT": project}
    else:
        key = dialogs.ask(
            "Ключ Gemini API",
            secret=True,
            note="Введення не відображається; ключ зберігається лише в .env у цій папці.",
            validate=lambda v: None if v else "Введіть ключ.",
        )
        values = {"LLM_PROVIDER": "gemini", "GEMINI_API_KEY": key}
    doctor.set_env_values(root / ".env", values)
    dialogs.done("Збережено", ".env")


def _vertex_login(root: Path, *, expired: bool = False) -> None:
    """Вхід у Google Cloud: запускає gcloud, якщо він є; інакше пояснює, що встановити."""
    gcloud = doctor.gcloud_path()
    if gcloud is None:
        console.print(
            "\n[yellow]Для Vertex AI потрібен вхід через Google Cloud CLI (gcloud), його не знайдено.[/]\n"
            f"  Встановіть: {doctor.GCLOUD_INSTALL_URL}\n"
            "  після встановлення запустіть `adn run` ще раз. Або скористайтеся ключем Gemini API."
        )
        if dialogs.confirm("Налаштувати Gemini API замість Vertex?", default=False):
            configure_llm(root, provider=2)
            return
        raise typer.Exit(1)
    why = "Термін дії входу минув. " if expired else ""
    if not dialogs.confirm(
        "Виконати вхід у Google Cloud зараз?" if not expired else "Повторити вхід у Google Cloud зараз?",
        note=f"{why}Відкриється браузер — увійдіть робочим обліковим записом. "
        "Якщо він не відкрився, скопіюйте посилання з цього вікна. Скасувати: Ctrl+C.",
    ):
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
    relogged = False  # повторний вхід пропонуємо раз: далі це вже не прострочений токен, а немає доступу
    for _ in range(MAX_ATTEMPTS):
        try:
            settings = doctor.load_settings()
        except SetupError as exc:
            fail(str(exc))
            raise typer.Exit(1) from exc

        config = doctor.check_llm_config(settings)
        if not config.ok:
            unset = not settings.project and not settings.api_key
            console.print(f"[yellow]{'Доступ до LLM ще не налаштовано.' if unset else config.detail}[/]")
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
        if result.relogin and not relogged:
            relogged = True
            _vertex_login(root, expired=True)  # з'ясовує gcloud, питає згоду, виходить при відмові
            continue
        if not dialogs.confirm("Змінити налаштування доступу?"):
            raise typer.Exit(1)
        configure_llm(root)

    fail("Налаштувати доступ не вдалося. Перевірте .env та запустіть `adn doctor`.")
    raise typer.Exit(1)
