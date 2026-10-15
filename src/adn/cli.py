"""CLI: `adn pdv remove-redundant` і `adn pdv parse`."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

import polars as pl
import typer

from adn import __version__
from adn.config import INCLUDE_COLUMN, ConfigError, MarketConfig, load_config
from adn.engine import LoopOptions, PickStrategy
from adn.filtering import remove_redundant
from adn.llm import LLMClient, LLMError, create_client
from adn.parsing import parse_fields
from adn.rules import PatternError, PatternList, ValuePatterns
from adn.settings import load_llm_settings
from adn.tables import TableError, read_table, resolve_column, write_table
from adn.ui import (
    console,
    fail,
    n,
    print_filter_stats,
    print_parse_stats,
    print_usage,
    step_progress,
)

# Колонка з описом у вихідному файлі реєстру ПДВ. Це схема джерела, а не знання про ринок.
PDV_DESCRIPTION_COLUMN = "Номенклатура товарів/послуг"

app = typer.Typer(
    name="adn",
    help="ADN — LLM-first нормалізація описів товарів за config.yaml ринку.",
    no_args_is_help=True,
    rich_markup_mode="rich",
    pretty_exceptions_show_locals=False,
)
pdv_app = typer.Typer(
    help="Реєстр ПДВ: відсів зайвих рядків і розбір характеристик з поля опису.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(pdv_app, name="pdv")

_PROJECT_RE = re.compile(r"^[\w][\w.\- ]*$")


def _version(value: bool) -> None:
    if value:
        console.print(f"adn {__version__}")
        raise typer.Exit


@app.callback()
def main(
    version: Annotated[
        bool, typer.Option("--version", callback=_version, is_eager=True, help="Показати версію.")
    ] = False,
) -> None:
    pass


def _check_project(value: str) -> str:
    if not _PROJECT_RE.match(value) or value.endswith((".", " ")):
        raise typer.BadParameter("лише літери, цифри, пробіл, '.', '-', '_' (без слешів)")
    return value


ProjectArg = Annotated[
    str,
    typer.Argument(
        callback=_check_project,
        metavar="PROJECT",
        help="Назва проєкту: підкаталог для збереження патернів (data/output/PROJECT).",
    ),
]
ConfigOpt = Annotated[
    Path,
    typer.Option(
        "--config",
        "-c",
        exists=True,
        dir_okay=False,
        readable=True,
        help="config.yaml ринку (name, description, fields).",
    ),
]
FileOpt = Annotated[
    Path,
    typer.Option(
        "--file",
        "-f",
        exists=True,
        dir_okay=False,
        readable=True,
        help="Вхідний xlsx (за замовчуванням оновлюється на місці).",
    ),
]
ColumnOpt = Annotated[str, typer.Option("--column", help="Колонка з описом товару.", show_default=True)]
SheetOpt = Annotated[str | None, typer.Option("--sheet", help="Назва аркуша (за замовчуванням — перший).")]
OutDirOpt = Annotated[
    Path | None,
    typer.Option(
        "--out-dir",
        file_okay=False,
        help="Каталог збереження патернів [dim](типово data/output/PROJECT)[/].",
    ),
]
OutputOpt = Annotated[
    Path | None,
    typer.Option(
        "--output",
        "-o",
        dir_okay=False,
        help="Записати таблицю в інший xlsx (за замовчуванням оновлюється --file).",
    ),
]
ModelOpt = Annotated[
    str | None,
    typer.Option("--model", "-m", help="Модель Gemini (перекриває LLM_MODEL / VERTEX_MODEL)."),
]
MaxCallsOpt = Annotated[
    int,
    typer.Option(
        "--max-calls",
        min=0,
        help="Ліміт викликів LLM [dim](на завдання, з повторами)[/]. 0 — лише застосувати "
        "збережені патерни, без LLM.",
    ),
]
ExamplesOpt = Annotated[
    int,
    typer.Option(
        "--examples",
        min=0,
        max=20,
        help="Скільки схожих незакритих рядків показувати моделі (контекст для узагальнення).",
    ),
]
PickOpt = Annotated[
    PickStrategy,
    typer.Option(
        "--pick",
        help="Який рядок брати наступним: [bold]first[/] — перший незакритий, "
        "[bold]frequent[/] — найчастіший опис (менше викликів).",
    ),
]
RetriesOpt = Annotated[
    int,
    typer.Option("--retries", min=0, max=5, help="Повтори, якщо відповідь не пройшла валідацію."),
]
FreshOpt = Annotated[
    bool,
    typer.Option("--fresh", help="Ігнорувати та скинути збережені патерни (почати з нуля)."),
]


def _out_dir(project: str, out_dir: Path | None) -> Path:
    return out_dir or Path("data/output") / project


def _load(
    config_path: Path, file: Path, column: str, sheet: str | None, *, require_fields: bool
) -> tuple[MarketConfig, pl.DataFrame, str]:
    config = load_config(config_path, require_fields=require_fields)
    with console.status(f"Читаю {file.name}…"):
        frame = read_table(file, sheet)
    return config, frame, resolve_column(frame, column)


def _llm(model: str | None) -> LLMClient:
    return create_client(load_llm_settings(model=model))


def _fail_exit(exc: Exception, saved_hint: str | None = None) -> typer.Exit:
    fail(str(exc))
    if saved_hint:
        console.print(f"[dim]{saved_hint}[/]")
    return typer.Exit(1)


@pdv_app.command("remove-redundant")
def remove_redundant_cmd(
    project: ProjectArg,
    config: ConfigOpt,
    file: FileOpt,
    column: ColumnOpt = PDV_DESCRIPTION_COLUMN,
    sheet: SheetOpt = None,
    out_dir: OutDirOpt = None,
    output: OutputOpt = None,
    model: ModelOpt = None,
    max_calls: MaxCallsOpt = 500,
    examples: ExamplesOpt = 4,
    pick: PickOpt = PickStrategy.FIRST,
    retries: RetriesOpt = 2,
    fresh: FreshOpt = False,
) -> None:
    """Відсіює рядки, що не описують об'єкт дослідження.

    Результат: ТОЙ ЖЕ ФАЙЛ (або -o) із колонкою [bold]include[/] (true/false),
    [bold]include_patterns.yml[/], [bold]exclude_patterns.yml[/].
    Повторний запуск продовжує з наявних патернів.
    """
    target = _out_dir(project, out_dir)
    include = PatternList(target / "include_patterns.yml")
    exclude = PatternList(target / "exclude_patterns.yml")
    try:
        market, frame, col = _load(config, file, column, sheet, require_fields=False)
        if fresh:
            include.clear()
            exclude.clear()
        else:
            include.load()
            exclude.load()
        console.print(
            f"[bold]{market.name}[/] · {n(frame.height)} рядків · колонка [cyan]{col}[/] · "
            f"патернів у проєкті: {len(include.items)} include / {len(exclude.items)} exclude"
        )
        llm = _llm(model)
        options = LoopOptions(max_calls=max_calls, examples=examples, pick=pick, retries=retries)
        with step_progress("remove-redundant") as on_step:
            result = remove_redundant(frame, col, market, llm, include, exclude, options, on_step)
    except KeyboardInterrupt:
        console.print("\n[yellow]Перервано.[/] Патерни збережено — повторіть команду, щоб продовжити.")
        raise typer.Exit(130) from None
    except (ConfigError, TableError, PatternError, LLMError) as exc:
        raise _fail_exit(exc, f"Знайдені патерни збережено в {target}; повторіть команду.") from exc

    destination = output or file
    sheet_name = sheet or "data"
    with console.status(f"Записую {destination.name}…"):
        write_table(result.frame, destination, sheet_name=sheet_name)

    print_filter_stats(result.stats)
    print_usage(llm)
    if result.stats.undecided:
        console.print(
            f"[yellow]Не вирішено {n(result.stats.undecided)} рядків[/] (ліміт викликів або збої). "
            "Повторіть команду, збільште --max-calls."
        )
    console.print(
        f"\n[bold green]Готово.[/]\n  файл:    {destination}\n  патерни: {include.path.parent}"
        f"/{{include,exclude}}_patterns.yml"
    )


@pdv_app.command("parse")
def parse_cmd(
    project: ProjectArg,
    config: ConfigOpt,
    file: FileOpt,
    column: ColumnOpt = PDV_DESCRIPTION_COLUMN,
    sheet: SheetOpt = None,
    out_dir: OutDirOpt = None,
    output: OutputOpt = None,
    model: ModelOpt = None,
    only: Annotated[
        list[str] | None,
        typer.Option("--only", help="Розібрати лише ці характеристики (можна повторювати)."),
    ] = None,
    max_calls: MaxCallsOpt = 500,
    examples: ExamplesOpt = 4,
    pick: PickOpt = PickStrategy.FIRST,
    retries: RetriesOpt = 2,
    fresh: FreshOpt = False,
) -> None:
    """Витягує характеристики з поля опису за [bold]fields[/] із конфігу.

    Результат: ТОЙ ЖЕ ФАЙЛ (або -o) із колонкою на кожну характеристику та [bold]patterns.yml[/]
    (характеристика → значення → патерни). Якщо у файлі є колонка [bold]include[/]
    (результат remove-redundant) — розбираються лише рядки з include = true.
    """
    target = _out_dir(project, out_dir)
    patterns = ValuePatterns(target / "patterns.yml")
    try:
        market, frame, col = _load(config, file, column, sheet, require_fields=True)
        patterns.load()
        if fresh:
            wanted = {name.casefold() for name in only} if only else None
            for name in market.fields:
                if wanted is None or name.casefold() in wanted:
                    patterns.clear(name)
        scoped = INCLUDE_COLUMN in frame.columns
        console.print(
            f"[bold]{market.name}[/] · {n(frame.height)} рядків · колонка [cyan]{col}[/] · "
            f"характеристик: {len(market.fields)}"
        )
        if not scoped:
            console.print(
                f"[dim]Колонки '{INCLUDE_COLUMN}' немає — розбираються всі рядки. "
                "Спершу запустіть remove-redundant, щоб не платити за зайве.[/]"
            )
        llm = _llm(model)
        options = LoopOptions(max_calls=max_calls, examples=examples, pick=pick, retries=retries)
        with step_progress("parse") as on_step:
            result = parse_fields(frame, col, market, llm, patterns, options, on_step, only)
        patterns.save()  # файл існує навіть якщо нових патернів не було
    except KeyboardInterrupt:
        console.print("\n[yellow]Перервано.[/] Патерни збережено — повторіть команду, щоб продовжити.")
        raise typer.Exit(130) from None
    except (ConfigError, TableError, PatternError, LLMError, ValueError) as exc:
        raise _fail_exit(exc, f"Знайдені патерни збережено в {target}; повторіть команду.") from exc

    destination = output or file
    sheet_name = sheet or "data"
    with console.status(f"Записую {destination.name}…"):
        write_table(result.frame, destination, sheet_name=sheet_name)

    print_parse_stats(result.scope_rows, result.stats)
    print_usage(llm)
    if any(s.undecided for s in result.stats):
        console.print(
            "[yellow]Частину рядків не розібрано[/] (ліміт викликів або збої). "
            "Повторіть команду, збільште --max-calls."
        )
    console.print(f"\n[bold green]Готово.[/]\n  файл:    {destination}\n  патерни: {patterns.path}")
