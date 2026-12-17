"""`adn run`: керований режим. Файл, конфіг і проєкт обираються в діалозі, кроки йдуть по черзі."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import polars as pl
import typer
import yaml
from rich.panel import Panel
from rich.table import Table

from adn import __version__, dialogs, onboarding
from adn.config import ConfigError, load_config
from adn.dialogs import Option
from adn.prompts import SEARCH_QUERIES
from adn.research import RESEARCH_FILE
from adn.steps import StepResult
from adn.tables import TableError, peek_columns, resolve_column, sheet_names
from adn.ui import console, fail, n
from adn.workspace import Refresh, init_workspace, is_workspace, refresh_workspace

if TYPE_CHECKING:
    from adn.cli import Source

SUPPORTED = {".xlsx", ".xlsm"}
YAML = {".yaml", ".yml"}
LABELS = {"pdv": "Реєстр ПДВ", "customs": "Митні декларації"}
OTHER_FORMATS = {".xls", ".csv"}


def _clean_path(raw: str) -> Path:
    """Шлях, вставлений у термінал (перетягуванням файла): без лапок і зайвих пробілів."""
    return Path(raw.strip().strip("'\"")).expanduser()


def list_inputs(folder: Path) -> list[Path]:
    return sorted(
        (p for p in folder.glob("*") if p.suffix.lower() in SUPPORTED and not p.name.startswith("~$")),
        key=lambda p: p.name.casefold(),
    )


def _xlsx_problem(raw: str) -> str | None:
    path = _clean_path(raw)
    if path.is_file() and path.suffix.lower() in SUPPORTED:
        return None
    return "Файл не знайдено або це не xlsx/xlsm. Вставте повний шлях або перетягніть файл у вікно."


def _ask_path() -> Path:
    raw = dialogs.ask(
        "Шлях до файла xlsx",
        note="Перетягніть файл у це вікно або вставте шлях.",
        validate=_xlsx_problem,
    )
    return _clean_path(raw)


def _pick_file(inputs: Path) -> Path:
    while True:
        files = list_inputs(inputs)
        if files:
            options = [Option(f.name) for f in files] + [Option("Інший файл…", "вказати шлях")]
            index = dialogs.select("Файл для обробки", options, note=f"Папка {inputs.as_posix()}/")
            if index < len(files):
                return files[index]
            return _ask_path()
        note = f"У {inputs.as_posix()}/ немає файлів xlsx. Покладіть туди таблицю."
        others = [p.name for p in inputs.glob("*") if p.suffix.lower() in OTHER_FORMATS]
        if others:
            note += (
                f" Знайдено {', '.join(others[:3])}: підтримується лише xlsx — "
                "збережіть файл у Excel як «Книга Excel (.xlsx)»."
            )
        index = dialogs.select(
            "Файл для обробки",
            [Option("Перевірити папку ще раз"), Option("Вказати шлях до файла"), Option("Вийти")],
            note=note,
        )
        if index == 1:
            return _ask_path()
        if index == 2:
            raise typer.Exit(0)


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
        _show_refresh(refresh_workspace(root))  # нова версія ADN: свої docs/ і приклади — оновити
        return
    if not dialogs.confirm(
        "Створити робочу структуру в цій папці?",
        note=f"{root} ще не підготовлена: потрібні configs/, data/, docs/ та .env.",
    ):
        raise typer.Exit(0)
    init_workspace(root)
    dialogs.done("Робоча структура", "створено")


def _show_refresh(done: Refresh | None) -> None:
    if done is None:
        return
    dialogs.done("ADN оновлено", f"{done.old or '0.5.0'} → {done.new}")
    if done.updated or done.created:
        dialogs.done("Документація й приклади", "оновлено (docs/, configs/examples/)")
    for source, kept in done.moved:
        console.print(f"[yellow]{source}[/] ви змінювали — збережено як [bold]{kept}[/]")
    if done.moved:
        console.print("[dim]Нова версія файлу — на старому місці; ваші конфіги в configs/ не змінено.[/]")


def _until_done(label: str, run: Callable[[bool], StepResult], max_calls: int) -> StepResult:
    """Крок, а за потреби його повтор: лишились рядки без рішення (ліміт викликів або збої)."""
    result = run(True)
    while result.unfinished:
        left = result.unfinished
        if not dialogs.confirm(
            f"Виконати {label} ще раз?",
            note=f"Лишилось {n(left)} рядків без рішення; повтор використає до {max_calls} викликів LLM.",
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
    _banner(root)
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
        index = dialogs.select(
            "Тип даних у файлі",
            [Option(LABELS[k], f"колонка «{sources[k].column}»") for k in sources],
            note="За заголовком файла тип визначити не вдалося.",
        )
        source_name = list(sources)[index]
    else:
        dialogs.done("Тип даних", f"{LABELS[source_name]} (визначено за колонками)")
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
    config_path = configs[
        dialogs.select(
            "Конфіг ринку",
            [Option(label, _market_name(path)) for path, label in configs],
            note="Опис ринку: які характеристики шукати в описах товарів.",
        )
    ][0]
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
        researched = (out_dir / RESEARCH_FILE).is_file()
        fresh = dialogs.confirm(
            "Почати проєкт з нуля?",
            default=False,
            note=f"Проєкт «{project}» має збережені рішення. «Ні» — продовжити з них (швидше й дешевше); "
            "«Так» — скинути їх"
            + (
                ", разом із групами й правками в аркуші Catalog (копія результату лишиться)"
                if researched
                else ""
            )
            + ".",
        )
    result_file = Path("data/output") / project / f"{project}_result.xlsx"

    steps = ["filter", *(["split"] if source.splittable else []), "parse"]
    _show_plan(
        market.name, config_path, file, source_name, project, fresh, result_file, steps, max_calls, root
    )
    if not dialogs.confirm("Запустити?"):
        raise typer.Exit(0)
    # Перший крок перепише результат з вихідного файла: правки в Catalog — спершу в research.yml.
    edits, backup = cli._keep_result_edits(project, config_path, result_file)
    if backup is not None:
        dialogs.done("Попередній результат", backup.name)
    if edits:
        dialogs.done("Правки з Catalog", f"{n(edits)} збережено")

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
        if outcome.pending and dialogs.confirm(
            "Переглянути пропозиції моделі зараз?",
            note=f"{n(outcome.pending)} пропозицій чекають вашого рішення.",
        ):
            cli._run_review(project, approve_all=False)
            stage("parse (застосування рішень)")
            outcome = cli._run_parse(project, config_path, result_file, None, None, 0, False, source)
        if outcome.unfilled:
            _research(project, config_path, result_file, source, outcome.unfilled, stage)
    except typer.Exit as exc:
        if exc.exit_code:
            console.print(
                f"\n[yellow]Крок {current['stage']} не завершено.[/] Знайдене збережено: "
                "повторіть `adn run` з тією самою назвою проєкту — прогін продовжиться."
            )
        raise

    catalog = (Path("data/output") / project / RESEARCH_FILE).is_file()
    console.print(
        Panel.fit(
            f"[bold]Результат[/]  {result_file.as_posix()}\n"
            + (
                "[dim]Аркуш Catalog: правте значення там — у даних видно одразу; "
                "наступний adn run їх запам'ятає.[/]\n"
                if catalog
                else ""
            )
            + "[dim]Продовжити чи повторити: adn run — збережені рішення підхопляться.[/]",
            title="[bold green]Готово[/]",
            border_style="green",
            padding=(0, 2),
        )
    )


def _research(
    project: str, config_path: Path, result_file: Path, source: Source, unfilled: int, stage
) -> None:
    """Необов'язковий крок: групи незаповненого (виклики моделі), потім — пошук за окремою згодою.

    Поля заново не питаються (--max-calls 0): від повтору parse аналітик уже відмовився чи
    він не дав прогресу. Пропозиції, що чекають review, не досліджуються."""
    from adn import cli

    if not dialogs.confirm(
        "Дослідити незаповнені характеристики?",
        default=False,
        note=f"{n(unfilled)} рядків мають порожні характеристики. ADN згрупує їх за товаром на аркуші "
        "Catalog (кілька викликів моделі, без пошуку в інтернеті) і покаже, скільки коштуватиме пошук.",
    ):
        return
    stage("research: групи")
    grouped = cli._run_parse(project, config_path, result_file, None, None, 0, False, source, True, 0)
    if not grouped.searchable:
        console.print("[dim]Груп, які може доповнити пошук, немає: Catalog можна заповнити вручну.[/]")
        return
    limit = SEARCH_QUERIES * grouped.searchable
    note = _search_note(grouped.searchable, limit)
    if not dialogs.confirm("Шукати значення в Google?", default=False, note=note):
        console.print("[dim]Без пошуку: групи вже на аркуші Catalog, значення можна вписати вручну.[/]")
        return
    stage("research: пошук")
    cli._run_parse(project, config_path, result_file, None, None, 0, False, source, True, limit)


def _search_note(groups: int, limit: int) -> str:
    from adn import cli

    price = cli._search_price()
    cost = f" ≈ ${limit * price / 1000:.2f}" if price else " (ціну не задано: LLM_PRICE_SEARCH_1K у .env)"
    return (
        f"Груп, які може доповнити пошук: {n(groups)}. До {n(limit)} запитів Google{cost}; "
        "безкоштовна місячна квота Google в оцінці не врахована. Знайдене — жовте, з джерелами "
        "в аркуші Catalog; перевірте його перед використанням."
    )


def _header_frame(file: Path) -> pl.DataFrame:
    """Порожня таблиця з колонками файла: перевірка назви колонки опису без читання даних."""
    return pl.DataFrame(schema=dict.fromkeys(peek_columns(file), pl.String))


def _ask_project(default: str) -> str:
    from adn import cli

    def problem(value: str) -> str | None:
        try:
            cli._check_project(value)
        except typer.BadParameter as exc:
            return exc.message
        return None

    return dialogs.ask(
        "Назва проєкту",
        default=default,
        note="Під цією назвою зберігаються рішення та результат; повторний запуск продовжить роботу.",
        validate=problem,
    )


def _market_name(path: Path) -> str:
    """Назва ринку з конфігу для підказки біля пункту; порожньо, якщо файл не читається."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return ""
    return str(data.get("name", "")) if isinstance(data, dict) else ""


def _banner(root: Path) -> None:
    grid = Table.grid(padding=(0, 2))
    grid.add_row("[dim]Робоча папка[/]", str(root))
    console.print(
        Panel.fit(grid, title=f"[bold]ADN {__version__}[/] · нормалізація описів товарів", padding=(0, 2))
    )


def _show_plan(
    market: str,
    config_path: Path,
    file: Path,
    source_name: str,
    project: str,
    fresh: bool,
    result_file: Path,
    steps: list[str],
    max_calls: int,
    root: Path,
) -> None:
    shown = file.relative_to(root) if file.is_relative_to(root) else file
    grid = Table.grid(padding=(0, 2))
    grid.add_row("[dim]Ринок[/]", market)
    grid.add_row("[dim]Джерело[/]", f"{LABELS[source_name]} · {shown.as_posix()}")
    grid.add_row("[dim]Проєкт[/]", project + (" [yellow](з нуля)[/]" if fresh else ""))
    grid.add_row("[dim]Результат[/]", result_file.as_posix())
    grid.add_row("[dim]Кроки[/]", f"{' → '.join(steps)}  [dim]· до {max_calls} викликів LLM на крок[/]")
    console.print(Panel.fit(grid, title="[bold]План запуску[/]", padding=(0, 2)))
    console.print("[dim]Вихідний файл не змінюється: результат пишеться в окрему таблицю.[/]")
