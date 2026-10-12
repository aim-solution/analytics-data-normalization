"""CLI нормалізатора товарних описів (інструмент аналітика)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from adn import __version__
from adn import ctx
from adn.project_ops import CANON, check_project, describe_input, init_project, peek_xlsx_headers

# --help друкується до callback, тому кодування — під час імпорту.
ctx.utf8_streams()

app = typer.Typer(
    help="Нормалізатор товарних описів — інструмент аналітика.\n\n"
         "A) новий файл профілю: adn run → xlsx → adn apply\n"
         "B) новий профіль:      adn project init → adn explore → xlsx → adn apply\n"
         "C) словник з еталону:  adn dict build / adn eval\n\n"
         "Сценарії: docs/tz/02-jak-pracjuvaty.md",
    no_args_is_help=False,
    add_completion=False,
)
review_app = typer.Typer(help="Рішення з review_queue (сумісність, те саме що apply)")
dict_app = typer.Typer(help="Словники")
project_app = typer.Typer(help="Профілі")
llm_app = typer.Typer(help="LLM (опційно)")
app.add_typer(review_app, name="review")
app.add_typer(dict_app, name="dict")
app.add_typer(project_app, name="project")
app.add_typer(llm_app, name="llm")
console = Console()


_NEW_PROJECT = "__new__"


def _project_option():
    """Профіль лише з прапорця або з вибору в терміналі. .env його не задає."""
    return typer.Option(None, "--project", help="папка профілю; без неї — вибір у терміналі")


def _ask_project(current: str | None = None) -> str | None:
    """Список профілів з назвами. None — скасовано."""
    import questionary
    choices = [
        questionary.Choice(f"{title}  ({rel})", value=rel)
        for rel, title in ctx.list_projects()
    ]
    choices.append(questionary.Choice("+ Новий профіль…", value=_NEW_PROJECT))
    known = {c.value for c in choices}
    picked = questionary.select(
        "Профіль", choices=choices,
        default=current if current in known else None,
    ).ask()
    if picked == _NEW_PROJECT:
        return _create_project()
    return picked


def _create_project() -> str | None:
    """Майстер project init. Повертає шлях нового профілю, якщо його створено."""
    before = {rel for rel, _ in ctx.list_projects()}
    _run_in_session(["project", "init"])
    created = [rel for rel, _ in ctx.list_projects() if rel not in before]
    return created[0] if created else None


def _need_project(project: str | None, *, yes: bool = False) -> str:
    """--project або вибір у терміналі. З --yes чи без термінала — помилка з переліком."""
    if project:
        return ctx.resolve_project(project)
    if not yes and sys.stdin.isatty():
        picked = _ask_project()
        if not picked:
            raise SystemExit(130)
        return ctx.resolve_project(picked)
    names = ", ".join(rel for rel, _ in ctx.list_projects()) or "немає"
    raise SystemExit(f"потрібен --project. Профілі: {names}")


def _link(path: str | Path) -> str:
    """Короткий шлях як клікабельне посилання (OSC 8); старі термінали покажуть просто текст."""
    from rich.markup import escape
    p = Path(path).resolve()
    return f"[link={p.as_uri()}]{escape(ctx.rel(p))}[/link]"


def _arg(path: str | Path) -> str:
    """Шлях усередині підказки-команди: короткий і готовий до копіювання."""
    from rich.markup import escape
    return escape(ctx.shell_arg(path))


def _os_user() -> str:
    return os.environ.get("USER") or os.environ.get("USERNAME") or "analyst"


def _output_folder(proj: str) -> Path:
    """Робочі xlsx цього профілю; якщо їх ще немає — уся data/output."""
    own = ctx.output_dir(proj, create=False)
    return own if ctx.xlsx_list(own) else ctx.ROOT / "data" / "output"


def _as_float(value):
    if isinstance(value, str) and value.endswith("%"):
        try:
            return float(value.strip("%")) / 100
        except ValueError:
            return None
    return value if isinstance(value, (int, float)) else None


def _want_json(typer_ctx: typer.Context) -> bool:
    return bool((typer_ctx.obj or {}).get("json"))


def _pick_xlsx(folder: Path, prompt: str, assume_yes: bool) -> str:
    files = ctx.xlsx_list(folder)
    if not files:
        raise SystemExit(f"Немає xlsx у {ctx.rel(folder)}")
    if assume_yes:
        if len(files) != 1:
            raise SystemExit(f"кілька файлів у {ctx.rel(folder)}, вкажіть шлях явно")
        return str(files[0])
    if len(files) == 1:
        return str(files[0])
    import questionary
    labels = []
    for p in files:
        labels.append(str(p.relative_to(ctx.ROOT)) if p.is_relative_to(ctx.ROOT) else str(p))
    choice = questionary.select(prompt, choices=labels).ask()
    if not choice:
        raise SystemExit(130)
    picked = Path(choice)
    return str(picked if picked.is_absolute() else ctx.ROOT / choice)


def _maybe_pick_sample() -> Path | None:
    """Сирий xlsx для перевірки колонок або None — лише yaml."""
    import questionary
    files = ctx.xlsx_list(ctx.ROOT / "data" / "input")
    if not files:
        return None
    only_yaml = "(лише yaml, без файла)"
    labels = [str(p.relative_to(ctx.ROOT)) if p.is_relative_to(ctx.ROOT) else str(p) for p in files]
    choice = questionary.select("Звірити колонки з файлом?", choices=[only_yaml, *labels]).ask()
    if choice is None:
        raise SystemExit(130)
    if choice == only_yaml:
        return None
    picked = Path(choice)
    return picked if picked.is_absolute() else ctx.ROOT / choice


def _gold_error(src: str, project_path: str) -> None:
    missing = []
    try:
        from normalizer.config import Project
        import openpyxl
        p = Project(project_path)
        mapping = (p.source or {}).get("columns") or {}
        wb = openpyxl.load_workbook(src, read_only=True, data_only=True)
        hdr = [c.value for c in next(wb[wb.sheetnames[0]].iter_rows(max_row=1))]
        wb.close()
        have = {str(h) for h in hdr if h}
        missing = [v for v in mapping.values() if v and v != "CHANGE_ME" and v not in have]
    except Exception:
        missing = []
    lines = [
        "Це схоже на еталон (є Product name / Subbrand / KD), не на сирий файл.",
    ]
    if missing:
        lines.append(f"Немає колонок source.yaml: {missing}")
    lines.append("Для еталону:  adn dict build   або   adn eval")
    raise SystemExit("\n".join(lines))


def _set_progress(bar, task_id, phase, total, done):
    """Смуга лише коли є відомий обсяг. Інакше лишається спінер."""
    current = next(t for t in bar.tasks if t.id == task_id)
    current.description = phase
    if total:
        current.total = total
        current.completed = done
    else:
        current.total = None
        current.completed = 0
    bar.refresh()


def _call_pipeline(pipe, *args, show_progress: bool = True, **kwargs):
    """Прогін зі спінером. Смуга з’являється лише на фазах із відомим обсягом."""
    confirm_llm = kwargs.pop("confirm_llm", None)
    if not show_progress or not sys.stderr.isatty():
        if confirm_llm is not None:
            kwargs["confirm_llm"] = confirm_llm
        return pipe(*args, **kwargs)
    from rich.progress import (BarColumn, MofNCompleteColumn, Progress,
                               SpinnerColumn, TextColumn, TimeElapsedColumn)
    from rich.text import Text

    class _BarWhenKnown(BarColumn):
        def render(self, task):
            if not task.total:
                return Text("")
            return super().render(task)

    class _CountWhenKnown(MofNCompleteColumn):
        def render(self, task):
            if not task.total:
                return Text("")
            return super().render(task)

    with Progress(
        SpinnerColumn(),
        TextColumn("[bold]{task.description}"),
        _BarWhenKnown(),
        _CountWhenKnown(),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    ) as bar:
        task = bar.add_task("Прогін", total=None)

        def hook(ev):
            _set_progress(
                bar, task,
                ev.get("phase") or "Прогін",
                ev.get("total"),
                ev.get("done") or 0,
            )

        if confirm_llm is not None:
            def guarded(plan):
                bar.stop()
                ok = confirm_llm(plan)
                if ok:
                    _set_progress(bar, task, "Запит до LLM", None, 0)
                    bar.start()
                return ok

            kwargs["confirm_llm"] = guarded

        return pipe(*args, **kwargs, progress=hook)


def _traffic(summary: dict) -> None:
    track_a = _as_float(summary.get("Закрито словником і правилами"))
    positions = _as_float(summary.get("Позицій на виході (рядок = позиція)"))
    review_share = _as_float(summary.get("Частка на перегляд"))
    kept = _as_float(summary.get("Пройшли префільтр"))
    raw = _as_float(summary.get("Сирих рядків"))
    track_share = (track_a / positions) if track_a is not None and positions else None
    first = str(summary.get("Перший прогін профілю") or "") == "так"
    uniq = summary.get("Унікальних формулювань у черзі")
    rows = [
        ("Сирих рядків", summary.get("Сирих рядків"), "—", "—"),
        ("Пройшли префільтр", summary.get("Пройшли префільтр"),
         "перший прогін — орієнтир далі" if first else "близько попереднього прогону",
         "увага" if kept == 0 else ("—" if first else "норма")),
        ("Словник і правила", f"{int(track_a)}/{int(positions)}" if track_share is not None else "—",
         "≥ 70%", "увага" if track_share is not None and track_share < 0.70 else "норма"),
        ("Частка в черзі", summary.get("Частка на перегляд"),
         "≤ 35%", "увага" if review_share is not None and review_share > 0.35 else "норма"),
    ]
    if uniq is not None:
        rows.append(("Формулювань у черзі", uniq, "аркуш, не всі рядки", "—"))
    table = Table(title="Підсумок обробки")
    table.add_column("Показник")
    table.add_column("Значення")
    table.add_column("Норма")
    table.add_column("Статус")
    for row in rows:
        table.add_row(*[str(x) if x is not None else "—" for x in row])
    console.print(table)
    if kept is not None and raw:
        console.print(f"Префільтр лишив {int(kept)} з {int(raw)} ({kept / raw:.0%}).")
    warn = summary.get("УВАГА: LLM не відпрацював")
    if warn:
        console.print(f"[yellow]LLM не відпрацював:[/] {warn}")
    tops = summary.get("_top_subbrands") or []
    if tops:
        table = Table(title="Що впізнано (топ Subbrand)")
        table.add_column("Рядків", justify="right")
        table.add_column("Subbrand")
        for name, n in tops:
            table.add_row(str(n), str(name))
        console.print(table)
    leftover = summary.get("_top_unmatched") or []
    if leftover:
        table = Table(title="Що лишилось (топ невпізнаних)")
        table.add_column("Входжень", justify="right")
        table.add_column("Фрагмент")
        for n, text in leftover:
            table.add_row(str(n), str(text))
        console.print(table)


def _invoke_menu(argv: list[str]) -> None:
    """Запуск підкоманди з меню так само, як з командного рядка.

    ``typer_ctx.invoke(функція)`` не розбирає опції: ``--project`` лишається
    об'єктом ``OptionInfo``, і ``Path()`` падає з ``TypeError``.
    """
    from typer.main import get_command
    click_app = get_command(app)
    sub = click_app.make_context("adn", argv)
    click_app.invoke(sub)


def _run_in_session(argv: list[str]) -> None:
    """Команда з меню. Помилка чи скасування повертають у меню, а не закривають сесію."""
    try:
        _invoke_menu(argv)
    except SystemExit as exc:
        code = exc.code
        if code in (None, 0):
            return
        if code == 130:
            console.print("[yellow]Скасовано[/]")
        elif isinstance(code, int):
            console.print(f"[red]Команда завершилась з кодом {code}[/]")
        else:
            console.print(f"[red]{code}[/]")
    except KeyboardInterrupt:
        console.print("[yellow]Скасовано[/]")
    except typer.Exit as exc:
        if exc.exit_code:
            console.print(f"[red]Команда завершилась з кодом {exc.exit_code}[/]")
    except typer.Abort:
        console.print("[yellow]Скасовано[/]")
    except typer.TyperException as exc:
        fmt = getattr(exc, "format_message", None)
        console.print(f"[red]{fmt() if fmt else exc}[/]")


_SESSION_ARGV = {
    "run": ["run"],
    "run_full": ["run", "--full"],
    "apply": ["apply"],
    "explore": ["explore"],
    "check": ["project", "check"],
    "open": ["open"],
    "learn": ["learn"],
}


def _session_menu(project: str | None) -> str | None:
    from questionary import Choice, Separator, select
    return select("Що зробити?", choices=[
        Choice("Обробити файл (run)", value="run"),
        Choice("Фінальний файл з аркушем normalized (run --full)", value="run_full"),
        Choice("Рішення з xlsx у словник (apply)", value="apply"),
        Choice("Аналіз описів у файлі (explore)", value="explore"),
        Choice("Перевірка профілю і файла (project check)", value="check"),
        Choice("Відкрити останній результат (open)", value="open"),
        Choice("LLM пропонує аліаси для нерозпізнаного (learn)", value="learn"),
        Separator(),
        Choice("Змінити профіль" if project else "Обрати профіль", value="switch"),
        Choice("Новий профіль (project init)", value="new"),
        Choice("Перевірка оточення (doctor)", value="doctor"),
        Choice("Довідка", value="help"),
        Choice("Вихід", value="exit"),
    ]).ask()


def _session(typer_ctx: typer.Context) -> None:
    """Профіль обирається раз і лишається до зміни або виходу з меню."""
    project: str | None = None
    while True:
        console.print()
        if project:
            title = ctx.project_title(ctx.ROOT / project)
            console.print(f"[bold]Профіль:[/] {title}  [dim]({project})[/]")
        else:
            console.print("[bold]Профіль:[/] [yellow]не обрано[/]")
        action = _session_menu(project)
        if action in (None, "exit"):
            return
        if action == "switch":
            project = _ask_project(project) or project
        elif action == "new":
            project = _create_project() or project
        elif action == "help":
            console.print(typer_ctx.get_help())
        elif action == "doctor":
            _run_in_session(["doctor", *(["--project", project] if project else [])])
        else:
            project = project or _ask_project()
            if project:
                _run_in_session([*_SESSION_ARGV[action], "--project", project])


@app.callback(invoke_without_command=True)
def _root(
    typer_ctx: typer.Context,
    json_out: bool = typer.Option(False, "--json", help="машинний JSON summary"),
):
    ctx.boot()
    typer_ctx.obj = {"json": json_out}
    if typer_ctx.invoked_subcommand is not None:
        return
    if not sys.stdin.isatty():
        console.print(typer_ctx.get_help())
        raise SystemExit(0)
    console.print(f"[bold]Нормалізатор товарних описів[/] — інструмент аналітика ({__version__})")
    _session(typer_ctx)


@app.command("run")
def run(
    typer_ctx: typer.Context,
    input: Optional[Path] = typer.Option(None, "--input", "-i", help="сирий xlsx"),
    output: Optional[Path] = typer.Option(None, "--output", "-o"),
    project: Optional[str] = _project_option(),
    no_cache: bool = typer.Option(False, "--no-cache"),
    yes: bool = typer.Option(False, "--yes"),
    full: bool = typer.Option(False, "--full", help="фінальний файл: додати аркуш normalized"),
):
    """Обробити сирий файл профілем. Без мережі, без запису в словник LLM.

    Типово пише робочий xlsx (як_працювати, preview, черга) без важкого аркуша normalized.
    Фінальний файл: adn run --project … --full
    """
    from normalizer.pipeline import run as pipe
    proj = _need_project(project, yes=yes)
    src = str(input) if input else _pick_xlsx(ctx.ROOT / "data" / "input", "Який сирий файл?", yes)
    if Path(src).name.startswith("~$"):
        raise SystemExit("тимчасовий файл Excel (~$...) ігнорується")
    if ctx.looks_like_gold(src):
        _gold_error(src, proj)
    out, _ignored = ctx.pick_output(output, proj, src, yes=yes, kind="run")
    if not yes and output is None and sys.stdin.isatty():
        import questionary
        if not questionary.confirm(f"Записати у {ctx.rel(out)}?", default=True).ask():
            raise SystemExit(130)
    try:
        summary = _call_pipeline(
            pipe, proj, src, str(out), llm_provider="none",
            use_cache=ctx.use_cache() and not no_cache,
            write_normalized=full,
            show_progress=not _want_json(typer_ctx),
        )
    except ValueError as e:
        raise SystemExit(
            f"Файл не відповідає профілю: {e}\n"
            "Перевірте source.yaml або що це саме сирий файл цього профілю."
        ) from e
    if _want_json(typer_ctx):
        console.print(json.dumps(summary, ensure_ascii=False, default=str))
    else:
        _traffic(summary)
        console.print(f"\nЗаписано: {_link(out)}")
        latest = Path(out).parent / "LATEST.txt"
        if latest.is_file():
            console.print(f"Вказівник: {_link(latest)}")
        pj = _arg(proj)
        if str(summary.get("Аркуш normalized") or "").startswith("пропущено: порожній"):
            console.print(f"[yellow]{summary['Аркуш normalized']}[/]")
            console.print(
                f"Далі: adn explore --project {pj} --export-clusters … → розмітити labeling_queue "
                f"→ adn apply --project {pj} → adn run --project {pj}"
            )
        else:
            if summary.get("Аркуш normalized"):
                console.print(summary["Аркуш normalized"])
            if full:
                console.print("Фінальний файл: аркуш normalized у цьому файлі. Спочатку відкрий аркуш preview.")
                console.print(f"      відкрити:  adn open --project {pj} --final")
            else:
                preview = ctx.preview_sidecar_path(out)
                if preview.is_file():
                    console.print(f"Перегляд (легкий файл): {_link(preview)}")
                console.print("Далі: аркуш як_працювати → preview → за потреби review_queue")
                console.print(f"      потім  adn apply --project {pj} --workbook {_arg(out)}")
                console.print(f"      фінальний файл:  adn run --project {pj} --input {_arg(src)} --full")


def _print_llm_plan(plan) -> None:
    """Факти запиту — таблицею, приклади — окремою. Питання сюди не входить."""
    if isinstance(plan, str):
        console.print(plan)
        return
    facts = Table(title="LLM-запит ще не надіслано", show_header=False)
    facts.add_column("Поле", style="bold")
    facts.add_column("Значення")
    facts.add_row("Модель", str(plan.get("model") or "—"))
    facts.add_row("Регіон", str(plan.get("location") or "—"))
    n = len(plan.get("calls") or [])
    facts.add_row("Викликів", f"{n} (по одному прикладу, не весь файл)")
    from rich.text import Text

    from normalizer.llm_budget import heat_style, meter

    tokens = int(plan.get("input_tokens") or plan.get("rough_tokens") or 0)
    limit = int(plan.get("token_limit") or 0)
    token_ratio = float(plan.get("token_ratio") or 0)
    cost = float(plan.get("cost_usd") or 0)
    budget = float(plan.get("budget_usd") or 0)
    cost_ratio = float(plan.get("cost_ratio") or 0)
    limit_label = str(limit or "—")
    if plan.get("limit_note"):
        limit_label = f"{limit} ({plan['limit_note']})"
    facts.add_row("Ліміт входу", limit_label)
    facts.add_row("Вхід", Text(
        f"{tokens} / {limit}   {meter(token_ratio)}  {token_ratio:.0%}",
        style=heat_style(token_ratio),
    ))
    facts.add_row("Оцінка", Text(
        f"${cost:.4f} / ${budget:.2f}   {meter(cost_ratio)}  {cost_ratio:.0%}",
        style=heat_style(cost_ratio),
    ))
    console.print(facts)
    samples = Table(title="Що піде в промпт")
    samples.add_column("#", justify="right")
    samples.add_column("Кластер", justify="right")
    samples.add_column("Фрагмент", overflow="fold")
    for i, call in enumerate(plan.get("calls") or [], start=1):
        frag = str(call.get("fragment") or "").replace("\n", " ")
        samples.add_row(str(i), str(call.get("cluster") or "—"), frag)
    console.print(samples)


def _confirm_key() -> bool:
    """Enter або Space — так, Esc — ні. Без набору y/n."""
    if sys.platform == "win32":
        import msvcrt
        return msvcrt.getwch() in {"\r", "\n", " "}
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        ch = sys.stdin.read(1)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    return ch in {"\r", "\n", " "}


def _ask_llm(plan) -> bool:
    """План окремо від питання. Прогрес на цей час уже зупинений."""
    _print_llm_plan(plan)
    console.print()
    if isinstance(plan, dict) and plan.get("blocked"):
        console.print(f"[red]Не надіслано:[/] {plan.get('block_reason')}")
        console.print("[dim]Підняти ліміт: --max-input-tokens N (не вище ADN_LLM_INPUT_TOKENS_MAX).[/]")
        return False
    if not sys.stdin.isatty():
        console.print("Немає інтерактивного термінала — запит не надіслано.")
        return False
    console.print("[bold]Надіслати ці запити?[/]  [dim]Enter або Space — так · Esc — ні[/]")
    try:
        return _confirm_key()
    except (OSError, AttributeError, ImportError):
        console.print("Не вдалося прочитати клавішу — запит не надіслано.")
        return False


@app.command("learn")
def learn(
    typer_ctx: typer.Context,
    input: Optional[Path] = typer.Option(None, "--input", "-i", help="сирий xlsx"),
    output: Optional[Path] = typer.Option(None, "--output", "-o"),
    project: Optional[str] = _project_option(),
    provider: str = typer.Option("vertex", "--provider", help="vertex | mock"),
    no_cache: bool = typer.Option(False, "--no-cache"),
    yes: bool = typer.Option(False, "--yes"),
    max_input_tokens: Optional[int] = typer.Option(
        None, "--max-input-tokens",
        help="Стеля вхідних токенів цієї партії. Не вище ADN_LLM_INPUT_TOKENS_MAX.",
    ),
):
    """LLM пропонує аліаси для нерозпізнаного. Окремо від run. Пише aliases_llm.csv.

    Перед викликом показує план і шкалу ліміту. Enter або Space надсилає, Esc скасовує.
    --yes підтверджує лише шлях файла, не відправку в модель.
    """
    from normalizer.learn import LlmCancelled
    from normalizer.pipeline import run as pipe
    proj = _need_project(project, yes=yes)
    src = str(input) if input else _pick_xlsx(ctx.ROOT / "data" / "input", "Який сирий файл?", yes)
    out, _ignored = ctx.pick_output(output, proj, src, yes=yes, kind="learn")
    try:
        summary = _call_pipeline(
            pipe, proj, src, str(out), llm_provider=provider,
            use_cache=ctx.use_cache() and not no_cache,
            show_progress=not _want_json(typer_ctx),
            confirm_llm=_ask_llm,
            llm_max_input_tokens=max_input_tokens,
        )
    except LlmCancelled:
        raise SystemExit(130)
    if _want_json(typer_ctx):
        console.print(json.dumps(summary, ensure_ascii=False, default=str))
        return
    _traffic(summary)
    console.print(f"\nЗаписано: {_link(out)}")
    console.print(f"Далі: перегляньте {_link(Path(proj) / 'dict' / 'aliases_llm.csv')}, "
                  f"потім adn dict build --project {_arg(proj)}")


@llm_app.command("check")
def llm_check(provider: str = typer.Option("vertex", "--provider")):
    """Один тестовий виклик LLM (ніколи не друкує токен)."""
    from normalizer.extract_llm import get as get_llm
    try:
        llm = get_llm(provider)
    except RuntimeError as e:
        raise SystemExit(f"Конфігурація: {e}")
    if not hasattr(llm, "ping"):
        console.print(f"Провайдер {llm.name}: мережевих викликів немає")
        return
    console.print(f"Провайдер : {llm.name}")
    console.print(f"Модель    : {getattr(llm, 'model', '—')}")
    err = llm.ping()
    console.print("Результат :", "OK" if not err else f"ПОМИЛКА\n{err}")
    if err:
        raise SystemExit(1)


@app.command("open")
def open_cmd(
    project: Optional[str] = _project_option(),
    path: Optional[Path] = typer.Option(None, "--path", help="явний xlsx; тоді --project не потрібен"),
    final: bool = typer.Option(
        False, "--final",
        help="останній фінальний файл adn run --full (FINAL.txt), не робочий",
    ),
):
    """Відкрити останній результат обробки в програмі ОС за замовчуванням."""
    import platform
    import subprocess

    if path is not None:
        dest = Path(path)
        if not dest.is_file():
            raise SystemExit(f"Немає файла: {ctx.rel(dest)}")
    else:
        proj = _need_project(project)
        dest = ctx.latest_run_xlsx(proj, final=final)
        if dest is None:
            folder = ctx.output_dir(proj, create=False)
            kind = "фінального файла (--full)" if final else "результату обробки"
            raise SystemExit(f"Немає {kind} в {ctx.rel(folder)}")
    system = platform.system()
    if system == "Darwin":
        subprocess.run(["open", str(dest)], check=False)
    elif system == "Windows":
        os.startfile(str(dest))  # type: ignore[attr-defined]
    else:
        subprocess.run(["xdg-open", str(dest)], check=False)
    console.print(f"Відкрито: {_link(dest)}")


@app.command("eval")
def eval_cmd(
    gold: Optional[Path] = typer.Option(None, "--gold"),
    gold_sheet: Optional[str] = typer.Option(None, "--gold-sheet"),
    pred: Optional[Path] = typer.Option(None, "--pred"),
    month: Optional[int] = typer.Option(None, "--month"),
    include_production: bool = typer.Option(False, "--include-production"),
    yes: bool = typer.Option(False, "--yes"),
):
    """Оцінка проти еталону: рядки джерела / позиції / назва."""
    from tools.evaluate import evaluate, print_report
    if not gold or not gold_sheet or not pred:
        if yes:
            raise SystemExit("потрібні --gold, --gold-sheet і --pred")
        import questionary
        gold = gold or Path(questionary.path("Еталонний xlsx").ask() or "")
        gold_sheet = gold_sheet or questionary.text("Аркуш еталону").ask()
        pred = pred or Path(questionary.path("Результат adn run (xlsx)").ask() or "")
        if not gold or not gold_sheet or not pred:
            raise SystemExit(130)
    if month is None:
        if yes:
            raise SystemExit("потрібен --month")
        import questionary
        raw = questionary.text("Місяць еталону для звірки (1–12)").ask()
        if not raw:
            raise SystemExit(130)
        month = int(raw)
    print_report(evaluate(str(gold), gold_sheet, str(pred), month, include_production))


@app.command("profile", hidden=True)
@app.command("explore")
def explore_cmd(
    input: Optional[Path] = typer.Option(None, "--input", "-i", help="сирий xlsx"),
    project: Optional[str] = _project_option(),
    description_col: Optional[str] = typer.Option(None, "--description-col"),
    hs_col: Optional[str] = typer.Option(None, "--hs-col"),
    export_clusters: Optional[Path] = typer.Option(None, "--export-clusters"),
    clusters: int = typer.Option(300, "--clusters"),
    yes: bool = typer.Option(False, "--yes"),
):
    """Аналіз описів у сирому файлі: скільки унікальних формулювань. Нічого не пише в профіль."""
    if input is None:
        input = Path(_pick_xlsx(ctx.ROOT / "data" / "input", "Який сирий файл?", yes))
    argv = ["--input", str(input), "--clusters", str(clusters)]
    proj_path = ctx.resolve_project(project) if project else None
    if proj_path:
        argv += ["--project", proj_path]
    if description_col:
        argv += ["--description-col", description_col]
    if hs_col:
        argv += ["--hs-col", hs_col]
    if export_clusters:
        dest, _ignored = ctx.pick_output(
            export_clusters, proj_path or "projects/_unscoped", str(input),
            yes=yes, kind="labeling-queue",
        )
        argv += ["--export-clusters", str(dest)]
        console.print(f"Черга розмітки: {_link(dest)}")
    from tools import profile_input
    profile_input.main(argv)


@app.command("doctor")
def doctor(project: Optional[str] = _project_option()):
    """Оточення і, якщо передано --project, профіль. Облікових даних не друкує."""
    from normalizer.env import get
    console.print(f"adn {__version__}")
    console.print(f"Python : {sys.version.split()[0]}")
    console.print(f"GOOGLE_CLOUD_PROJECT задано : {'так' if get('GOOGLE_CLOUD_PROJECT') else 'ні'}")
    console.print("Налаштування LLM — з оточення або .env, не з профілю. "
                  "Доступ — gcloud auth application-default login.")
    if not project:
        console.print("Профіль : не задано. Для перевірки yaml: adn doctor --project projects/<id>")
        return
    path = ctx.resolve_project(project)
    errs = check_project(path)
    console.print(f"Профіль : {_link(path)}")
    if errs:
        for e in errs:
            console.print(f"  [red]• {e}[/]")
        raise SystemExit(1)
    console.print("  перевірка yaml: OK")


@app.command("apply")
def apply_cmd(
    workbook: Optional[Path] = typer.Option(None, "--workbook", "-w",
                                            help="xlsx з labeling_queue і/або review_queue"),
    reviewed: Optional[Path] = typer.Option(None, "--reviewed", hidden=True),
    labeled: Optional[Path] = typer.Option(None, "--labeled", hidden=True),
    project: Optional[str] = _project_option(),
    dry_run: bool = typer.Option(False, "--dry-run"),
    yes: bool = typer.Option(False, "--yes"),
    author: Optional[str] = typer.Option(None, "--author"),
):
    """Рішення з одного xlsx → словник. CSV аналітик не редагує."""
    from tools.import_labels import apply_workbook
    proj = _need_project(project, yes=yes)
    path = workbook or reviewed or labeled
    dest = str(path) if path else _pick_xlsx(_output_folder(proj), "Який робочий xlsx?", yes)
    apply_workbook(proj, dest, dry_run=dry_run,
                   author=author or _os_user())


@review_app.command("apply")
def review_apply(
    reviewed: Optional[Path] = typer.Option(None, "--reviewed"),
    project: Optional[str] = _project_option(),
    dry_run: bool = typer.Option(False, "--dry-run"),
    yes: bool = typer.Option(False, "--yes"),
    author: Optional[str] = typer.Option(None, "--author"),
):
    """Те саме, що adn apply (сумісність)."""
    from tools.import_labels import apply_workbook
    proj = _need_project(project, yes=yes)
    dest = str(reviewed) if reviewed else _pick_xlsx(_output_folder(proj), "Який робочий xlsx?", yes)
    apply_workbook(proj, dest, dry_run=dry_run,
                   author=author or _os_user())


@dict_app.command("build")
def dict_build(
    gold: Path = typer.Option(..., "--gold"),
    sheet: str = typer.Option(..., "--sheet", "--gold-sheet"),
    project: Optional[str] = _project_option(),
):
    """Зібрати робочі csv з еталону + шари manual/mined/llm."""
    from tools.build_taxonomy import main as build_main
    proj = _need_project(project)
    out = str(Path(proj) / "dict")
    build_main(["--source", str(gold), "--sheet", sheet, "--out", out])


@dict_app.command("mine")
def dict_mine(
    input: Optional[Path] = typer.Option(None, "--input"),
    gold: Optional[Path] = typer.Option(None, "--gold"),
    gold_sheet: Optional[str] = typer.Option(None, "--gold-sheet"),
    month: Optional[int] = typer.Option(None, "--month"),
    project: Optional[str] = _project_option(),
    min_count: int = typer.Option(10, "--min-count"),
    apply: bool = typer.Option(False, "--apply"),
    yes: bool = typer.Option(False, "--yes"),
):
    """Пропозиції аліасів зі звірки сирий ↔ еталон."""
    from tools.mine_aliases import main as mine_main
    proj = _need_project(project, yes=yes)
    if not input or not gold or not gold_sheet:
        if yes:
            raise SystemExit("потрібні --input, --gold і --gold-sheet")
        import questionary
        input = input or Path(questionary.path("Сирий xlsx").ask() or "")
        gold = gold or Path(questionary.path("Еталонний xlsx").ask() or "")
        gold_sheet = gold_sheet or questionary.text("Аркуш еталону").ask()
        if not input or not gold or not gold_sheet:
            raise SystemExit(130)
    if month is None:
        if yes:
            raise SystemExit("потрібен --month")
        import questionary
        raw = questionary.text("Місяць еталону для звірки (1–12)").ask()
        if not raw:
            raise SystemExit(130)
        month = int(raw)
    argv = ["--project", proj, "--input", str(input), "--gold", str(gold),
            "--gold-sheet", gold_sheet, "--month", str(month), "--min-count", str(min_count)]
    if apply:
        argv.append("--apply")
    mine_main(argv)


@dict_app.command("import-labels")
def dict_import_labels(
    labeled: Path = typer.Option(..., "--labeled"),
    project: Optional[str] = _project_option(),
    dry_run: bool = typer.Option(False, "--dry-run"),
):
    """Те саме, що adn apply на labeling_queue (сумісність)."""
    from tools.import_labels import apply_workbook
    apply_workbook(_need_project(project), str(labeled), dry_run=dry_run)


@project_app.command("init")
def project_init(
    project_id: Optional[str] = typer.Option(None, "--id"),
    title: Optional[str] = typer.Option(None, "--title"),
    input: Optional[Path] = typer.Option(None, "--input"),
    yes: bool = typer.Option(False, "--yes"),
):
    """Майстер нового профілю з шаблону projects/_template."""
    pid = project_id
    ttl = title
    xlsx = str(input) if input else None
    cols: dict[str, str] = {}
    sheet: int | str = 0
    hs, keys = [], []
    if not yes:
        import questionary
        pid = pid or questionary.text("Ідентифікатор профілю [a-z0-9-]").ask()
        if not pid:
            raise SystemExit(130)
        ttl = ttl or questionary.text("Назва профілю (для людей)", default=pid).ask()
        if not xlsx:
            pick = questionary.path("Зразок сирого xlsx (Enter щоб пропустити)").ask()
            xlsx = pick or None
        if xlsx:
            names, _hdr = peek_xlsx_headers(xlsx)
            sh = questionary.select("Аркуш", choices=names).ask()
            sheet = names.index(sh) if sh in names else 0
            _names, hdr = peek_xlsx_headers(xlsx, sheet)
            guess = {
                "description": next((h for h in hdr if "CCD" in h or "TXT" in h), None),
                "hs_code": next((h for h in hdr if h in ("TV", "HS", "HS Code")), None),
                "company": next((h for h in hdr if h in ("UKR", "UA Company")), None),
                "company_code": next((h for h in hdr if h in ("PR", "KD")), None),
                "date": next((h for h in hdr if h in ("DATA", "Date")), None),
                "month": next((h for h in hdr if h in ("M", "Month")), None),
                "year": next((h for h in hdr if h in ("Y", "Year")), None),
                "direction": next((h for h in hdr if h in ("IM_EX",)), None),
            }
            for key in CANON:
                default = guess.get(key) or ""
                ans = questionary.select(
                    f"Колонка для {key}",
                    choices=["(пропустити)"] + hdr,
                    default=default if default in hdr else "(пропустити)",
                ).ask()
                if ans and ans != "(пропустити)":
                    cols[key] = ans
            raw_hs = questionary.text(
                "Коди товарів (HS / УКТЗЕД) для відбору, через кому (можна порожньо)").ask() or ""
            hs = [x.strip() for x in raw_hs.split(",") if x.strip()]
            raw_k = questionary.text(
                "Ключові слова для відбору рядків, через кому (можна порожньо)").ask() or ""
            keys = [x.strip() for x in raw_k.split(",") if x.strip()]
    if not pid:
        raise SystemExit("потрібен --id (або інтерактивний режим без --yes)")
    dest = init_project(pid, ttl or pid, source_xlsx=xlsx, columns=cols or None,
                        sheet=sheet, hs_codes=hs, keywords=keys)
    console.print(f"Створено {_link(dest)}")
    nxt = f"Далі: adn project check --project {_arg(dest)}" + (f" --input {_arg(xlsx)}" if xlsx else "")
    console.print(nxt)


@project_app.command("check")
def project_check(
    project: Optional[str] = _project_option(),
    input: Optional[Path] = typer.Option(None, "--input"),
):
    """Валідація yaml і колонок файлу."""
    path = _need_project(project)
    if input is None and sys.stdin.isatty():
        input = _maybe_pick_sample()
    errs = check_project(path, str(input) if input else None)
    if errs:
        for e in errs:
            console.print(f"[red]• {e}[/]")
        raise SystemExit(1)
    console.print("OK")
    if input:
        info = describe_input(path, str(input))
        others = [s for s in info["sheets"] if s != info["sheet"]]
        console.print(f"Аркуш даних: {info['sheet']}")
        if others:
            console.print(f"Інші аркуші (не читаємо): {', '.join(others[:4])}")
        console.print(f"Колонок: {info['n_columns']}; опис: {info['description_col']}")
        for i, sample in enumerate(info["samples"], start=1):
            console.print(f"  приклад {i}: {sample}")


@project_app.command("migrate")
def project_migrate(project: Optional[str] = _project_option()):
    """Дописати project.yaml schema_version=2, якщо немає."""
    import yaml
    path = Path(_need_project(project))
    meta_p = path / "project.yaml"
    if meta_p.exists():
        console.print("project.yaml уже є")
        return
    meta_p.write_text(yaml.safe_dump({
        "id": path.name, "title": path.name, "schema_version": 2,
        "created_by": "adn project migrate",
    }, allow_unicode=True, sort_keys=False), encoding="utf-8")
    parse = path / "parse.yaml"
    if not parse.exists():
        parse.write_text("# порожньо = типові правила segment.py\n", encoding="utf-8")
    console.print("Міграція schema_version=2: OK")


def main():
    ctx.boot()
    app()


if __name__ == "__main__":
    main()
