"""CLI: `adn pdv` і `adn customs` — ті самі filter/parse, різна колонка опису."""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated

import polars as pl
import typer
from rich.markup import escape
from rich.text import Text

from adn import __version__, dialogs, doctor, guided, onboarding
from adn.config import (
    ADN_GROUP_COLUMN,
    ADN_KEY_COLUMN,
    INCLUDE_COLUMN,
    ITEM_TEXT_COLUMN,
    ConfigError,
    MarketConfig,
    load_config,
)
from adn.derive import DERIVED_FILE, DerivedStore
from adn.dialogs import Option
from adn.engine import MAX_PROMPT_CHARS, CatalogKey, ClipMode, LoopOptions
from adn.filtering import filter_rows
from adn.llm import LLMClient, LLMError, create_client
from adn.parsing import PENDING_FILE, parse_fields
from adn.research import (
    CATALOG_SHEET,
    RESEARCH_FILE,
    ResearchReport,
    ResearchStore,
    apply_catalog_edits,
    catalog_sheet,
)
from adn.rules import EMPTY_VALUE, PatternError, PatternList, PendingStore, RowMarks, ValuePatterns
from adn.settings import load_llm_settings
from adn.splitting import SplitCache, split_rows
from adn.steps import StepResult
from adn.tables import (
    TableError,
    ensure_writable,
    read_table,
    resolve_column,
    sheet_names,
    write_research_workbook,
    write_table,
)
from adn.ui import (
    console,
    fail,
    n,
    print_filter_stats,
    print_parse_stats,
    print_split_stats,
    print_usage,
    step_progress,
)
from adn.workspace import init_workspace

# Схема джерела даних (реєстр ПДВ, митні декларації): колонка, вікно промпта, ключ каталогу.
# Не знання про ринок — усе ринкове приходить із config.yaml.
PDV_PROMPT_CHARS = MAX_PROMPT_CHARS
CUSTOMS_PROMPT_CHARS = 6000  # декларація повністю; обрізання (початок + кінець) — лише запобіжник


@dataclass(frozen=True)
class Source:
    name: str  # підкоманда: pdv | customs
    column: str
    prompt_chars: int
    catalog_key: CatalogKey = CatalogKey.FULL
    clip_mode: ClipMode = ClipMode.HEAD
    examples: int = 4
    retries: int = 2  # повторна перевірка value=null на закритому полі їх не витрачає
    splittable: bool = False  # чи є команда split (кілька товарів в одному рядку)
    amount_columns: tuple[str, ...] = ()  # числові колонки рядка, що діляться між товарами
    code_column: str = ""  # код товару (УКТЗЕД) для `codes` конфігу


PDV = Source(
    name="pdv", column="Номенклатура товарів/послуг", prompt_chars=PDV_PROMPT_CHARS, code_column="Код УКТЗЕД"
)
CUSTOMS = Source(
    name="customs",
    column="CCD_SD_TXT",
    prompt_chars=CUSTOMS_PROMPT_CHARS,
    catalog_key=CatalogKey.STABLE,
    clip_mode=ClipMode.ENDS,
    examples=1,
    retries=1,
    splittable=True,
    amount_columns=("KOL1", "KOL2", "GRNF", "USDF", "GRN", "USD"),
    code_column="TV",
)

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
customs_app = typer.Typer(
    help="Митні декларації: відсів зайвих рядків і розбір характеристик з поля опису.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(pdv_app, name="pdv")
app.add_typer(customs_app, name="customs")



@app.command("init")
def init_command(
    folder: Annotated[
        Path,
        typer.Argument(help="Робоча папка (створюється, якщо немає).", show_default="поточна"),
    ] = Path(),
) -> None:
    """Створює робочу папку: configs/ з прикладами, data/, docs/ і .env.

    Наявні файли (зокрема .env) не перезаписуються — команду можна запускати повторно.
    """
    root = folder.resolve()
    items = init_workspace(root)
    for item in items:
        mark = "[green]+[/]" if item.created else "[dim]=[/]"
        console.print(f"{mark} {item.path.relative_to(root).as_posix()}")
    new = sum(i.created for i in items)
    console.print(f"\nГотово: {root} (створено {new}, без змін {len(items) - new}).")
    console.print(
        "Далі: покладіть xlsx у [bold]data/input/[/] і запустіть [bold]adn run[/]; доступ до LLM "
        "налаштується під час першого запуску (або командою [bold]adn setup[/]). "
        "Шпаргалка: docs/cheatsheet.md."
    )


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
        help="Вхідний xlsx (за замовчуванням оновлюється на місці: лише дані, без форматування; "
        "книгу з кількома аркушами — лише через -o).",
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
MaxCallsOpt = Annotated[
    int,
    typer.Option(
        "--max-calls",
        min=0,
        help="Ліміт викликів LLM [dim](на завдання, з повторами)[/]. 0 — лише застосувати "
        "збережені патерни, без LLM.",
    ),
]
FreshOpt = Annotated[
    bool,
    typer.Option("--fresh", help="Ігнорувати та скинути збережені патерни (почати з нуля)."),
]
ResearchOpt = Annotated[
    bool,
    typer.Option(
        "--research",
        help="Після розбору згрупувати невирішені описи за товаром і показати їх на аркуші "
        "[bold]Catalog[/] (виклики моделі, без пошуку в інтернеті).",
    ),
]
SearchOpt = Annotated[
    int,
    typer.Option(
        "--max-search",
        min=0,
        help="З --research: ліміт пошукових запитів Google [dim](тарифікуються окремо від токенів)[/]. "
        "Один пошук — на групу. 0 — лише групи, без пошуку.",
    ),
]
OnlyOpt = Annotated[
    list[str] | None,
    typer.Option("--only", help="Розібрати лише ці характеристики (можна повторювати)."),
]


def _write(frame: pl.DataFrame, destination: Path) -> None:
    try:
        with console.status(f"Записую {destination.name}…"):
            write_table(frame, destination, sheet_name="data")
    except TableError as exc:
        raise _fail_exit(exc) from exc


def _out_dir(project: str) -> Path:
    return Path("data/output") / project


def _load(
    config_path: Path,
    file: Path,
    source: Source,
    output: Path | None,
    *,
    require_fields: bool,
    items: bool = False,
    catalog: bool = False,
) -> tuple[MarketConfig, pl.DataFrame, str]:
    """`items=True` — читати текст товару після split (`item_text`), якщо він є.

    `catalog=True` — команда сама перезаписує аркуш Catalog (parse), тож книга data + Catalog
    допустима на місці; інші команди його втратили б."""
    config = load_config(config_path, require_fields=require_fields)
    if output is None or output.resolve() == file.resolve():
        sheets = sheet_names(file)
        if len(sheets) > 1 and not (catalog and set(sheets) <= {"data", CATALOG_SHEET}):
            raise TableError(
                f"{file.name} має {len(sheets)} аркуші(в); запис на місці збереже лише перший. "
                "Вкажіть -o інший.xlsx."
            )
    with console.status(f"Читаю {file.name}…"):
        frame = read_table(file, None)
    if items and ITEM_TEXT_COLUMN in frame.columns:
        return config, frame, ITEM_TEXT_COLUMN
    return config, frame, resolve_column(frame, source.column)


def _llm(command: str) -> LLMClient:
    return create_client(load_llm_settings().for_command(command))


def _search_price() -> float | None:
    """Ціна 1000 запитів Google з .env (LLM_PRICE_SEARCH_1K) для оцінки; None — не задано."""
    try:
        return load_llm_settings().price_search_1k
    except Exception:  # оцінка не має зупиняти роботу: без ціни показуємо лише кількість
        return None


def _keep_result_edits(project: str, config: Path, result: Path) -> tuple[int, Path | None]:
    """adn run перед новим прогоном: перший крок перепише результат з вихідного файла.

    Правки аналітика з аркуша Catalog — у research.yml, а сам результат — копією поруч
    (`<назва>.prev.xlsx`). Повертає кількість правок і шлях копії (None — результату ще немає)."""
    if not result.is_file():
        return 0, None
    backup = result.with_name(f"{result.stem}.prev{result.suffix}")
    try:  # файл відкрито в Excel: зупинитись до копії, інакше вона затре попередню, а запуск впаде
        ensure_writable(result)
    except TableError as exc:
        raise _fail_exit(exc) from exc
    try:
        shutil.copy2(result, backup)
        market = load_config(config, require_fields=True)
        research = ResearchStore(_out_dir(project) / RESEARCH_FILE).load()
        return _catalog_edits([result], research, market), backup
    except OSError as exc:
        raise _fail_exit(TableError(f"Не вдалося зберегти копію {result.name}: {exc}")) from exc
    except (ConfigError, TableError, PatternError) as exc:
        raise _fail_exit(exc, f"Попередній результат збережено: {backup}.") from exc


def _options(max_calls: int, source: Source, market: MarketConfig) -> LoopOptions:
    return LoopOptions(
        max_calls=max_calls,
        prompt_chars=source.prompt_chars,
        catalog_key=source.catalog_key,
        clip_mode=source.clip_mode,
        examples=source.examples,
        retries=source.retries,
    )


def _fail_exit(exc: Exception, saved_hint: str | None = None) -> typer.Exit:
    fail(str(exc))
    if saved_hint:
        console.print(f"[dim]{saved_hint}[/]")
    return typer.Exit(1)


def _outside_codes(frame: pl.DataFrame, market: MarketConfig, source: Source) -> pl.Series | None:
    """Рядки, код товару яких не починається з жодного з `codes` конфігу."""
    if not market.codes:
        return None
    if source.code_column not in frame.columns:
        raise ConfigError(f"у конфігу є codes, але у файлі немає колонки {source.code_column!r}")
    digits = frame[source.code_column].cast(pl.String).str.replace_all(r"\D", "")
    inside = pl.select(pl.any_horizontal([digits.str.starts_with(c) for c in market.codes])).to_series()
    return ~inside.fill_null(False)


def _run_filter(
    project: str,
    config: Path,
    file: Path,
    output: Path | None,
    max_calls: int,
    fresh: bool,
    source: Source,
) -> StepResult:
    target = _out_dir(project)
    include = PatternList(target / "include_patterns.yml")
    exclude = PatternList(target / "exclude_patterns.yml")
    marks = RowMarks(target / "rows.yml")
    try:
        market, frame, col = _load(config, file, source, output, require_fields=False)
        marks.load()
        if fresh:
            include.clear()
            exclude.clear()
            marks.clear_filter()
        else:
            include.load()
            exclude.load()
        console.print(
            f"[bold]{market.name}[/] · {n(frame.height)} рядків · колонка [cyan]{col}[/] · "
            f"патернів у проєкті: {len(include.items)} include / {len(exclude.items)} exclude"
        )
        llm = _llm("filter")
        options = _options(max_calls, source, market)
        with step_progress("filter") as on_step:
            outside = _outside_codes(frame, market, source)
            result = filter_rows(
                frame, col, market, llm, include, exclude, options, on_step, marks, outside
            )
    except KeyboardInterrupt:
        console.print("\n[yellow]Перервано.[/] Патерни збережено — повторіть команду, щоб продовжити.")
        raise typer.Exit(130) from None
    except (ConfigError, TableError, PatternError, LLMError) as exc:
        raise _fail_exit(exc, f"Знайдені патерни збережено в {target}; повторіть команду.") from exc

    destination = output or file
    _write(result.frame, destination)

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
    return StepResult(unfinished=result.stats.undecided)


def _run_parse(
    project: str,
    config: Path,
    file: Path,
    output: Path | None,
    only: list[str] | None,
    max_calls: int,
    fresh: bool,
    source: Source,
    research_on: bool = False,
    max_search: int = 0,
) -> StepResult:
    target = _out_dir(project)
    patterns = ValuePatterns(target / "patterns.yml")
    marks = RowMarks(target / "rows.yml")
    pending = PendingStore(target / PENDING_FILE)
    research = ResearchStore(target / RESEARCH_FILE)
    derived = DerivedStore(target / DERIVED_FILE)
    try:
        market, frame, col = _load(
            config, file, source, output, require_fields=True, items=True, catalog=True
        )
        patterns.load()
        marks.load()
        pending.load()
        derived.load()
        wanted = {name.casefold() for name in only} if only else None
        if fresh and wanted is None:
            research.clear()  # і групи: їх складено за попередніми рішеннями
        else:
            research.load()
        if fresh:
            for name in market.fields:
                if wanted is None or name.casefold() in wanted:
                    patterns.clear(name)
                    marks.clear_field(name)
                    pending.clear_field(name)
                    derived.clear_field(name)
                    if wanted is not None:
                        research.clear_field(name)
        # Правки аналітика з Catalog — у research.yml до розбору: запис файлу нижче перезапише аркуш.
        edits = _catalog_edits([file, output or file], research, market)
        scoped = INCLUDE_COLUMN in frame.columns
        console.print(
            f"[bold]{market.name}[/] · {n(frame.height)} рядків · колонка [cyan]{col}[/] · "
            f"характеристик: {len(market.fields)}"
        )
        if not scoped:
            console.print(
                f"[dim]Колонки '{INCLUDE_COLUMN}' немає — розбираються всі рядки. "
                "Спершу запустіть filter, щоб не платити за зайве.[/]"
            )
        llm = _llm("parse")
        options = replace(
            _options(max_calls, source, market),
            research=research_on or max_search > 0,
            max_search=max_search,
        )
        with step_progress("parse") as on_step:
            result = parse_fields(
                frame, col, market, llm, patterns, options, on_step, only, marks, pending, research, derived
            )
        patterns.save()  # файл існує навіть якщо нових патернів не було
    except KeyboardInterrupt:
        console.print("\n[yellow]Перервано.[/] Патерни збережено — повторіть команду, щоб продовжити.")
        raise typer.Exit(130) from None
    except (ConfigError, TableError, PatternError, LLMError, ValueError) as exc:
        raise _fail_exit(exc, f"Знайдені патерни збережено в {target}; повторіть команду.") from exc

    destination = output or file
    if result.research is None:
        _write(result.frame.drop(ADN_KEY_COLUMN, ADN_GROUP_COLUMN, strict=False), destination)
    else:
        try:
            with console.status(f"Записую {destination.name}…"):
                write_research_workbook(
                    result.frame,
                    destination,
                    catalog=catalog_sheet(research, market.field_specs(), result.research),
                    cells=result.research_cells,
                    hidden_columns=(ADN_KEY_COLUMN, ADN_GROUP_COLUMN),
                    catalog_sheet=CATALOG_SHEET,
                )
        except TableError as exc:
            raise _fail_exit(exc) from exc

    print_parse_stats(result.scope_rows, result.stats)
    print_usage(llm)
    if any(s.undecided for s in result.stats):
        console.print(
            "[yellow]Частину рядків не розібрано[/] (ліміт викликів або збої). "
            "Повторіть команду, збільште --max-calls."
        )
    if len(pending):
        console.print(
            f"[yellow]{n(len(pending))} пропозицій моделі чекають рішення:[/] "
            f"adn {source.name} review {project}, далі parse --max-calls 0."
        )
    if edits:
        console.print(
            f"Правок аналітика з аркуша {CATALOG_SHEET}: {n(edits)} (збережено в {research.path.name})."
        )
    if result.research is not None:
        _print_research(result.research, llm)
    researched = sum(int(cell.rows.sum()) for cell in result.research_cells)
    if researched:
        console.print(
            f"[yellow]{n(researched)} клітинок — припущення research[/] (жовті; джерела й обґрунтування — "
            f"аркуш {CATALOG_SHEET}; правка там одразу видна в даних, наступний parse її запам'ятає)."
        )
    console.print(f"\n[bold green]Готово.[/]\n  файл:    {destination}\n  патерни: {patterns.path}")
    return StepResult(
        unfinished=sum(s.undecided for s in result.stats),
        pending=len(pending),
        unfilled=result.unfilled,
        searchable=result.research.queued if result.research is not None else 0,
    )


def _print_research(report: ResearchReport, llm: LLMClient) -> None:
    if not (report.groups or report.skipped or report.ungrouped):
        return
    parts = [f"груп {n(report.groups)}"]
    if report.unsearchable:
        parts.append(f"без ідентифікатора {n(report.unsearchable)}")
    parts.append(f"досліджено {n(report.searched)}")
    if report.searched:
        parts.append(f"знайдено значень {n(report.found)}, без значення {n(report.empty)}")
    parts.append(f"запитів Google {n(llm.usage.searches)}")
    console.print("Research: " + " · ".join(parts))
    if report.skipped:
        console.print(f"[dim]Описів без жодної вирішеної характеристики (не шукались): {n(report.skipped)}")
    if report.ungrouped:
        console.print(f"[yellow]Не згруповано описів: {n(report.ungrouped)}[/] — наступний parse спробує ще.")
    if report.failed:
        console.print(f"[yellow]Збій структури відповіді: {n(report.failed)} груп[/]")
    if report.budget_hit:
        console.print(
            "[yellow]Ліміт пошуків вичерпано[/] — решта груп у Catalog без значень; "
            "повторіть parse з більшим --max-search."
        )


def _catalog_edits(paths: list[Path], research: ResearchStore, market: MarketConfig) -> int:
    """Значення, які аналітик змінив в аркуші Catalog, — у research.yml (до розбору).

    Читає вхідний файл і файл результату (-o): Catalog живе там, куди його записав попередній parse."""
    changed = 0
    rejected: list[str] = []
    for path in dict.fromkeys(p.resolve() for p in paths):
        if path.is_file() and CATALOG_SHEET in sheet_names(path):
            rows = read_table(path, CATALOG_SHEET).to_dicts()
            changed += apply_catalog_edits(research, rows, market.field_specs(), rejected)
    if rejected:
        console.print(
            f"[yellow]Правки з аркуша {CATALOG_SHEET} не прийнято ({n(len(rejected))}):[/] значення поза "
            f"переліком чи не одне число виміру; Catalog буде перезаписано попереднім значенням. "
            f"[dim]{', '.join(rejected[:5])}[/]"
        )
    return changed


def _marked(text: str, entry: dict[str, object], value: str) -> Text:
    """Повний рядок, де виділено збіг шаблону моделі та число значення (без обрізання)."""
    shown = Text(text, style="dim")
    shown.pad_left(2)
    marks: list[str] = []
    pattern = str(entry.get("pattern") or "")
    if pattern:
        marks.append(pattern)
    for number in re.findall(r"\d+(?:[.,]\d+)?", value):
        marks.append(
            r"(?<![\d.,])" + re.escape(number.replace(",", ".")).replace(r"\.", "[.,]") + r"(?![\d])"
        )
    for mark in marks:
        try:
            shown.highlight_regex(re.compile(mark, re.IGNORECASE), "bold yellow")
        except re.error:
            continue
    return shown


def _run_review(project: str, approve_all: bool) -> None:
    """Пропозиції з pending.yml → точні рішення в rows.yml (approve) або «значення немає» (reject)."""
    target = _out_dir(project)
    pending = PendingStore(target / PENDING_FILE)
    marks = RowMarks(target / "rows.yml")
    try:
        pending.load()
        marks.load()
    except PatternError as exc:
        raise _fail_exit(exc) from exc
    items = pending.items()
    if not items:
        console.print("Пропозицій на review немає.")
        return
    approved = rejected = 0
    for i, (field, key, entry) in enumerate(items, 1):
        value = str(entry.get("value", ""))
        if not approve_all:
            console.print(f"\n[bold]{i}/{len(items)}[/] · [cyan]{field}[/] → [bold]{value}[/]")
            console.print(_marked(str(entry.get("text") or entry.get("preview", "")), entry, value))
            console.print(f"  [dim]шаблон моделі: {entry.get('pattern', '')}[/]")
            for reason in entry.get("reasons") or []:
                console.print(f"  [yellow]відхилено:[/] {reason}")
            choice = "arsq"[
                dialogs.select(
                    "Що зробити з пропозицією?",
                    [
                        Option("Прийняти", f"значення «{value}»"),
                        Option("Значення немає", "характеристики в описі немає"),
                        Option("Пропустити", "вирішити пізніше"),
                        Option("Завершити перегляд"),
                    ],
                    default=2,
                )
            ]
            if choice == "q":
                break
            if choice not in {"a", "r"}:
                continue
        else:
            choice = "a"
        marks.add_field_key(field, key, value if choice == "a" else EMPTY_VALUE)
        pending.drop(field, [key])
        approved += choice == "a"
        rejected += choice == "r"
    console.print(
        f"\nПрийнято {n(approved)}, «значення немає» {n(rejected)}, лишилось {n(len(pending))}. "
        "Застосуйте: parse --max-calls 0."
    )


def _run_split(
    project: str,
    config: Path,
    file: Path,
    output: Path | None,
    max_calls: int,
    fresh: bool,
    source: Source,
    all_quantities: bool = False,
) -> StepResult:
    target = _out_dir(project)
    cache = SplitCache(target / "splits.yml")
    try:
        market, frame, col = _load(config, file, source, output, require_fields=False)
        if fresh:
            cache.clear()
        else:
            cache.load()
        console.print(
            f"[bold]{market.name}[/] · {n(frame.height)} рядків · колонка [cyan]{col}[/] · "
            f"розбито раніше: {len(cache.data)} описів"
        )
        if INCLUDE_COLUMN not in frame.columns:
            console.print(
                f"[dim]Колонки '{INCLUDE_COLUMN}' немає — розбираються всі рядки. "
                "Спершу запустіть filter, щоб не платити за зайве.[/]"
            )
        llm = _llm("split")
        options = _options(max_calls, source, market)
        with step_progress("split") as on_step:
            result = split_rows(
                frame,
                col,
                market,
                llm,
                cache,
                options,
                source.amount_columns,
                on_step,
                all_quantities=all_quantities,
            )
    except KeyboardInterrupt:
        console.print("\n[yellow]Перервано.[/] Розбиті описи збережено — повторіть команду, щоб продовжити.")
        raise typer.Exit(130) from None
    except (ConfigError, TableError, PatternError, LLMError, ValueError) as exc:
        raise _fail_exit(exc, f"Розбиті описи збережено в {cache.path}; повторіть команду.") from exc

    destination = output or file
    _write(result.frame, destination)

    print_split_stats(result.stats)
    print_usage(llm)
    if result.stats.failed:
        console.print(
            f"[yellow]Не розбито {n(result.stats.failed)} рядків[/] (ліміт викликів або збої) — "
            "вони лишились цілими. Повторіть split на результаті filter, збільште --max-calls."
        )
    console.print(f"\n[bold green]Готово.[/]\n  файл:    {destination}\n  розбиття: {cache.path}")
    return StepResult(unfinished=result.stats.failed)


def _bind_source(group: typer.Typer, source: Source) -> None:
    @group.command("filter")
    def filter_cmd(
        project: ProjectArg,
        config: ConfigOpt,
        file: FileOpt,
        output: OutputOpt = None,
        max_calls: MaxCallsOpt = 500,
        fresh: FreshOpt = False,
    ) -> None:
        """Відсіює рядки, що не описують об'єкт дослідження.

        Результат: ТОЙ ЖЕ ФАЙЛ (або -o) із колонкою [bold]include[/] (true/false),
        [bold]include_patterns.yml[/], [bold]exclude_patterns.yml[/].
        Повторний запуск продовжує з наявних патернів.
        """
        _run_filter(project, config, file, output, max_calls, fresh, source)

    @group.command("parse")
    def parse_cmd(
        project: ProjectArg,
        config: ConfigOpt,
        file: FileOpt,
        output: OutputOpt = None,
        only: OnlyOpt = None,
        max_calls: MaxCallsOpt = 500,
        fresh: FreshOpt = False,
        research: ResearchOpt = False,
        max_search: SearchOpt = 0,
    ) -> None:
        """Витягує характеристики з поля опису за [bold]fields[/] із конфігу.

        Результат: ТОЙ ЖЕ ФАЙЛ (або -o) із колонкою на кожну характеристику та [bold]patterns.yml[/]
        (характеристика → значення → патерни). Якщо у файлі є колонка [bold]include[/]
        (результат filter) — розбираються лише рядки з include = true.

        З [bold]--research[/] невирішене після розбору групується за товаром на аркуші
        [bold]Catalog[/]; з [bold]--max-search N[/] кожна група ще й шукається в Google (платно).
        Пропозиції моделі з [bold]review[/] розглядаються першими: research їх не чіпає.
        """
        _run_parse(
            project, config, file, output, only, max_calls, fresh, source, research, max_search
        )

    @group.command("review")
    def review_cmd(
        project: ProjectArg,
        approve_all: Annotated[
            bool, typer.Option("--approve-all", help="Прийняти всі пропозиції без питань.")
        ] = False,
    ) -> None:
        """Переглядає відповіді моделі, які parse не прийняв автоматично ([bold]pending.yml[/]).

        a — прийняти значення для цього рядка (rows.yml), r — «значення немає», s — пропустити.
        Потім parse з --max-calls 0 застосує рішення без LLM.
        """
        _run_review(project, approve_all)

    if not source.splittable:
        return

    @group.command("split")
    def split_cmd(
        project: ProjectArg,
        config: ConfigOpt,
        file: FileOpt,
        output: OutputOpt = None,
        max_calls: MaxCallsOpt = 500,
        fresh: FreshOpt = False,
        all_quantities: Annotated[
            bool,
            typer.Option(
                "--all-quantities",
                help="Питати модель і про рядки з одним товаром, щоб заповнити його кількість та "
                "одиницю [dim](приблизно вдвічі більше викликів)[/].",
            ),
        ] = False,
    ) -> None:
        """Розбиває рядок із кількома товарами на окремі записи товарів ринку.

        Запускати між filter і parse. Результат: ТОЙ ЖЕ ФАЙЛ (або -o), де кожен товар ринку —
        окремий рядок із [bold]item_text[/] (його читає parse), [bold]item_share[/], кількістю й
        одиницею товару ([bold]item_quantity[/], [bold]item_unit[/]) і пропорційно поділеними
        числовими колонками; товари поза ринком відкидаються. Розбиття кешується в
        [bold]splits.yml[/]. Повторний split запускайте на результаті filter, не split.
        Рядок з одним товаром лишається цілим без моделі (його кількість не заповнюється), якщо
        не вказано [bold]--all-quantities[/].
        """
        _run_split(project, config, file, output, max_calls, fresh, source, all_quantities)


@app.command("run")
def run_command(max_calls: MaxCallsOpt = 500) -> None:
    """Керований режим: оберіть файл і конфіг — ADN виконає всі кроки по черзі.

    Перевіряє налаштування, визначає джерело даних (реєстр ПДВ чи митні декларації), виконує
    filter → (split) → parse й пропонує review. Вихідний файл не змінюється: результат
    лягає в [bold]data/output/<проєкт>/[/]. Повторний запуск продовжує з збереженого.
    """
    guided.run_guided(max_calls)


@app.command("setup")
def setup_command() -> None:
    """Налаштовує доступ до LLM (записує .env) і перевіряє, що він працює."""
    root = Path.cwd()
    init_workspace(root, full=False)
    onboarding.configure_llm(root)
    onboarding.ensure_ready(root)


@app.command("doctor")
def doctor_command(
    offline: Annotated[
        bool, typer.Option("--offline", help="Без пробного запиту до LLM (лише локальні перевірки).")
    ] = False,
) -> None:
    """Перевіряє, чи все готово до роботи: папки, налаштування, вхід у Google Cloud, зв'язок з LLM."""
    try:
        settings = doctor.load_settings()
    except doctor.SetupError as exc:
        raise _fail_exit(exc) from exc
    checks = doctor.run_checks(Path.cwd(), settings, online=not offline)
    for check in checks:
        onboarding.show(check)
    if not all(c.ok for c in checks):
        raise typer.Exit(1)
    console.print("\nУсе готово до роботи.")


@app.command("check-config")
def check_config_command(
    path: Annotated[
        Path,
        typer.Argument(
            exists=True, dir_okay=False, readable=True, metavar="CONFIG", help="config.yaml ринку."
        ),
    ],
) -> None:
    """Перевіряє config.yaml ринку й показує, як ADN його прочитає."""
    try:
        market = load_config(path, require_fields=True)
    except ConfigError as exc:
        raise _fail_exit(exc) from exc
    console.print(f"[green]✓[/] {escape(path.name)}: конфіг коректний.")
    console.print(f"  Ринок: [bold]{escape(market.name)}[/]")
    console.print(f"  Характеристик: {len(market.fields)}")
    for spec in market.field_specs():
        if spec.is_measure:
            kind = "вимір"
        elif spec.is_closed:
            kind = f"перелік із {len(spec.values)} значень"
        else:
            kind = "вільний текст"
        if spec.is_derived:
            kind += f", похідна від «{escape(str(spec.source))}» (не з тексту опису)"
        console.print(f"    • {escape(spec.name)} — {kind}")
    if market.codes:
        console.print(f"  Коди товару: {', '.join(market.codes)}")
    if len(market.description) < 200:
        console.print(
            "[yellow]  Опис короткий. Від нього залежить якість: вкажіть, що входить, що не входить "
            "і як відносити товар до значень переліків (docs/config-guide.md).[/]"
        )


_bind_source(pdv_app, PDV)
_bind_source(customs_app, CUSTOMS)
