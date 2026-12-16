"""`adn run`: керований режим. Файл, конфіг і проєкт обираються в діалозі, кроки йдуть по черзі."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import polars as pl
import typer

from adn import __version__, onboarding
from adn.config import ConfigError, load_config
from adn.steps import StepResult
from adn.tables import TableError, peek_columns, resolve_column, sheet_names
from adn.ui import console, fail, n
from adn.workspace import init_workspace, is_workspace

if TYPE_CHECKING:
    from adn.cli import Source

SUPPORTED = {".xlsx", ".xlsm"}
YAML = {".yaml", ".yml"}
LABELS = {"pdv": "Реєстр ПДВ", "customs": "Митні декларації"}
OTHER_FORMATS = {".xls", ".csv"}


def _choose(title: str, labels: list[str], default: int = 1) -> int:
    console.print(f"\n[bold]{title}[/]")
    for i, label in enumerate(labels, 1):
        console.print(f"  {i}. {label}")
    while True:
        raw = typer.prompt("Номер", default=str(default)).strip()
        if raw.isdigit() and 1 <= int(raw) <= len(labels):
            return int(raw)
        console.print(f"[yellow]Введіть номер від 1 до {len(labels)}.[/]")


def _clean_path(raw: str) -> Path:
    """Шлях, вставлений у термінал (перетягуванням файла): без лапок і зайвих пробілів."""
    return Path(raw.strip().strip("'\"")).expanduser()


def list_inputs(folder: Path) -> list[Path]:
    return sorted(
        (p for p in folder.glob("*") if p.suffix.lower() in SUPPORTED and not p.name.startswith("~$")),
        key=lambda p: p.name.casefold(),
    )


def _pick_file(inputs: Path) -> Path:
    while True:
        files = list_inputs(inputs)
        if files:
            labels = [f.name for f in files] + ["Інший файл (вказати шлях)"]
            index = _choose("Файл для обробки", labels)
            if index <= len(files):
                return files[index - 1]
            raw = typer.prompt("Шлях до xlsx")
        else:
            console.print(f"\nУ {inputs.as_posix()}/ немає файлів xlsx. Покладіть туди таблицю.")
            others = [p.name for p in inputs.glob("*") if p.suffix.lower() in OTHER_FORMATS]
            if others:
                console.print(
                    f"[yellow]Знайдено {', '.join(others[:3])}: підтримується лише xlsx — "
                    "збережіть файл у Excel як «Книга Excel (.xlsx)».[/]"
                )
            raw = typer.prompt(
                "Шлях до xlsx (порожньо — перевірити папку ще раз, q — вийти)", default="", show_default=False
            )
            if raw.strip().lower() == "q":
                raise typer.Exit(0)
            if not raw.strip():
                continue
        path = _clean_path(raw)
        if path.is_file() and path.suffix.lower() in SUPPORTED:
            return path
        console.print("[yellow]Файл не знайдено або це не xlsx/xlsm.[/]")


def _has_column(columns: list[str], wanted: str) -> bool:
    norm = " ".join(wanted.split()).casefold()
    return any(" ".join(c.split()).casefold() == norm for c in columns)


def detect_source(file: Path, sources: dict[str, Source]) -> str | None:
    """Джерело за колонкою опису в заголовку файла: ПДВ чи митні декларації."""
    columns = peek_columns(file)
    return next((name for name, source in sources.items() if _has_column(columns, source.column)), None)


def list_configs(root: Path, source: str) -> list[tuple[Path, str]]:
    """Конфіги для вибору: свої (configs/*.yaml), потім приклади цього джерела й загальний шаблон."""
    configs = root / "configs"
    own = sorted(p for p in configs.glob("*") if p.suffix in YAML)
    examples = configs / "examples"
    shared = sorted(p for p in (examples / source).glob("*") if p.suffix in YAML)
    generic = sorted(p for p in examples.glob("*") if p.suffix in YAML)
    return (
        [(p, p.relative_to(root).as_posix()) for p in own]
        + [(p, f"приклад: {p.relative_to(root).as_posix()}") for p in shared + generic]
    )


def default_project(stem: str) -> str:
    name = re.sub(r"[^\w.\- ]+", "_", stem).strip(" .-")
    return name or "project"


def _ensure_workspace(root: Path) -> None:
    if is_workspace(root):
        init_workspace(root, full=False)  # докладає відсутні папки й .env, решту не чіпає
        return
    if not typer.confirm(
        f"Папка {root} ще не підготовлена. Створити тут configs/, data/, docs/ та .env?", default=True
    ):
        raise typer.Exit(0)
    init_workspace(root)
    console.print("[green]Структуру створено.[/]")


def _until_done(label: str, run: Callable[[bool], StepResult], max_calls: int) -> StepResult:
    """Крок, а за потреби його повтор: лишились рядки без рішення (ліміт викликів або збої)."""
    result = run(True)
    while result.unfinished:
        left = result.unfinished
        if not typer.confirm(
            f"{label}: лишилось {n(left)} рядків без рішення. Виконати ще раз (до {max_calls} викликів)?",
            default=True,
        ):
            break
        result = run(False)
        if result.unfinished >= left:
            console.print("[yellow]Прогресу немає — рядки, ймовірно, потребують правки конфігу.[/]")
            break
    return result


def run_guided(max_calls: int) -> None:
    from adn import cli  # імпорт тут: cli імпортує цей модуль для команди `run`

    sources = {"pdv": cli.PDV, "customs": cli.CUSTOMS}
    root = Path.cwd()
    console.print(f"[bold]ADN {__version__}[/] · робоча папка: {root}")
    _ensure_workspace(root)
    onboarding.ensure_ready(root)

    # 1. Файл і джерело
    file = _pick_file(root / "data" / "input")
    try:
        source_name = detect_source(file, sources)
        sheets = sheet_names(file)
    except TableError as exc:
        fail(str(exc))
        raise typer.Exit(1) from exc
    if source_name is None:
        index = _choose("Тип даних у файлі", [LABELS[k] for k in sources])
        source_name = list(sources)[index - 1]
    else:
        console.print(f"Джерело даних визначено за колонками: [bold]{LABELS[source_name]}[/]")
    source = sources[source_name]
    if len(sheets) > 1:
        console.print(f"[yellow]У книзі {len(sheets)} аркуші; обробляється перший: «{sheets[0]}».[/]")

    # 2. Конфіг
    configs = list_configs(root, source_name)
    if not configs:
        fail("У configs/ немає жодного конфігу. Скопіюйте приклад із configs/examples/ і змініть його.")
        raise typer.Exit(1)
    if not any(not label.startswith("приклад") for _, label in configs):
        console.print(
            "[dim]Власних конфігів ще немає: скопіюйте приклад у configs/ і змініть "
            "(docs/config-guide.md).[/]"
        )
    config_path = configs[_choose("Конфіг ринку", [label for _, label in configs]) - 1][0]
    try:
        market = load_config(config_path, require_fields=True)
        resolve_column(_header_frame(file), source.column)
    except (ConfigError, TableError) as exc:
        fail(str(exc))
        console.print("[dim]Перевірити конфіг: adn check-config <файл>. Довідка: docs/config-guide.md.[/]")
        raise typer.Exit(1) from exc

    # 3. Проєкт
    project = _ask_project(default_project(file.stem))
    out_dir = root / "data" / "output" / project
    fresh = False
    if any(out_dir.glob("*.yml")):
        console.print(
            f"Проєкт «{project}» має збережені рішення: ADN продовжить із них, це швидше й дешевше."
        )
        fresh = typer.confirm("Почати з нуля? Збережені рішення проєкту буде скинуто.", default=False)
    result_file = Path("data/output") / project / f"{project}_result.xlsx"

    steps = ["filter", *(["split"] if source.splittable else []), "parse"]
    console.print(
        f"\n[bold]План[/]\n"
        f"  Ринок:     {market.name} ({config_path.relative_to(root).as_posix()})\n"
        f"  Джерело:   {LABELS[source_name]}\n"
        f"  Файл:      {file.relative_to(root).as_posix() if file.is_relative_to(root) else file}\n"
        f"  Проєкт:    {project}{' (з нуля)' if fresh else ''}\n"
        f"  Результат: {result_file.as_posix()} (вихідний файл не змінюється)\n"
        f"  Кроки:     {' → '.join(steps)}; до {max_calls} викликів LLM на крок"
    )
    if not typer.confirm("Запустити?", default=True):
        raise typer.Exit(0)

    # 4. Кроки: перший читає вихідний файл і пише результат, наступні доповнюють результат
    current = {"stage": ""}

    def stage(name: str) -> None:
        current["stage"] = name
        console.rule(f"[bold]{name}[/]")

    try:
        stage("filter")
        _until_done(
            "filter",
            lambda first: cli._run_filter(
                project, config_path, file if first else result_file, result_file if first else None,
                max_calls, fresh and first, source,
            ),
            max_calls,
        )
        if source.splittable:
            stage("split")
            cli._run_split(project, config_path, result_file, None, max_calls, fresh, source)
        stage("parse")
        outcome = _until_done(
            "parse",
            lambda first: cli._run_parse(
                project, config_path, result_file, None, None, max_calls, fresh and first, source
            ),
            max_calls,
        )
        if outcome.pending:
            console.print(f"\n{n(outcome.pending)} пропозицій моделі чекають вашого рішення.")
            if typer.confirm("Переглянути зараз?", default=True):
                cli._run_review(project, approve_all=False)
                stage("parse (застосування рішень)")
                cli._run_parse(project, config_path, result_file, None, None, 0, False, source)
    except typer.Exit as exc:
        if exc.exit_code:
            console.print(
                f"\n[yellow]Крок {current['stage']} не завершено.[/] Знайдене збережено: "
                "повторіть `adn run` з тією самою назвою проєкту — прогін продовжиться."
            )
        raise

    console.print(
        f"\n[bold green]Готово.[/] Результат: {result_file}\n"
        "Продовжити чи повторити: adn run (збережені рішення підхопляться)."
    )


def _header_frame(file: Path) -> pl.DataFrame:
    """Порожня таблиця з колонками файла: перевірка назви колонки опису без читання даних."""
    return pl.DataFrame(schema=dict.fromkeys(peek_columns(file), pl.String))


def _ask_project(default: str) -> str:
    from adn import cli

    while True:
        name = typer.prompt("Назва проєкту (під нею зберігаються рішення)", default=default).strip()
        try:
            return cli._check_project(name)
        except typer.BadParameter as exc:
            console.print(f"[yellow]{exc.message}[/]")
