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
from adn.project_ops import CANON, check_project, init_project, peek_xlsx_headers

app = typer.Typer(
    help="Нормалізатор товарних описів — інструмент аналітика.\n\n"
         "A) звичайний місяць:  adn run\n"
         "B) новий ринок:       adn project init\n"
         "C) словник з еталону: adn dict build / adn eval\n\n"
         "Сценарії: docs/tz/02-jak-pracjuvaty.md",
    no_args_is_help=False,
    add_completion=False,
)
review_app = typer.Typer(help="Зворотний зв'язок з черги")
dict_app = typer.Typer(help="Словники")
project_app = typer.Typer(help="Профілі ринку")
llm_app = typer.Typer(help="Опційний трек Б (LLM)")
app.add_typer(review_app, name="review")
app.add_typer(dict_app, name="dict")
app.add_typer(project_app, name="project")
app.add_typer(llm_app, name="llm")
console = Console()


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
        raise SystemExit(f"Немає xlsx у {folder}")
    if assume_yes:
        if len(files) != 1:
            raise SystemExit(f"кілька файлів у {folder}, вкажіть шлях явно")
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


def _traffic(summary: dict) -> None:
    track_a = _as_float(summary.get("Закрито треком А (словник+правила)"))
    positions = _as_float(summary.get("Позицій на виході (рядок = позиція)"))
    review_share = _as_float(summary.get("Частка на перегляд"))
    kept = _as_float(summary.get("Пройшли префільтр"))
    raw = _as_float(summary.get("Сирих рядків"))
    track_share = (track_a / positions) if track_a is not None and positions else None
    rows = [
        ("Сирих рядків", summary.get("Сирих рядків"), "—", "—"),
        ("Пройшли префільтр", summary.get("Пройшли префільтр"),
         "близько минулого місяця",
         "увага" if kept == 0 else "норма"),
        ("Трек А", f"{int(track_a)}/{int(positions)}" if track_share is not None else "—",
         "≥ 70%", "увага" if track_share is not None and track_share < 0.70 else "норма"),
        ("Частка в черзі", summary.get("Частка на перегляд"),
         "≤ 35%", "увага" if review_share is not None and review_share > 0.35 else "норма"),
    ]
    table = Table(title="Світлофор прогону")
    table.add_column("Показник")
    table.add_column("Значення")
    table.add_column("Норма")
    table.add_column("Статус")
    for row in rows:
        table.add_row(*[str(x) if x is not None else "—" for x in row])
    console.print(table)
    if kept is not None and raw:
        console.print(f"Префільтр лишив {int(kept)} з {int(raw)} ({kept / raw:.0%}).")
    warn = summary.get("УВАГА: трек Б не відпрацював")
    if warn:
        console.print(f"[yellow]Трек Б не відпрацював:[/] {warn}")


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
    console.print(f"[bold]Нормалізатор товарних описів[/] — інструмент аналітика ({__version__})\n")
    import questionary
    choice = questionary.select(
        "Що зробити?",
        choices=[
            "Прогін місяця (run)",
            "Перевірка оточення (doctor)",
            "Новий профіль (project init)",
            "Довідка",
            "Вихід",
        ],
    ).ask()
    if choice == "Прогін місяця (run)":
        typer_ctx.invoke(run)
    elif choice == "Перевірка оточення (doctor)":
        typer_ctx.invoke(doctor)
    elif choice == "Новий профіль (project init)":
        typer_ctx.invoke(project_init)
    elif choice == "Довідка":
        console.print(typer_ctx.get_help())
    else:
        raise SystemExit(0)


@app.command("run")
def run(
    typer_ctx: typer.Context,
    input: Optional[Path] = typer.Option(None, "--input", "-i", help="сирий xlsx"),
    output: Optional[Path] = typer.Option(None, "--output", "-o"),
    project: Optional[str] = typer.Option(None, "--project"),
    no_cache: bool = typer.Option(False, "--no-cache"),
    yes: bool = typer.Option(False, "--yes"),
):
    """Прогін місяця. Без мережі, без запису в словник LLM."""
    from normalizer.pipeline import run as pipe
    proj = ctx.resolve_project(project)
    src = str(input) if input else _pick_xlsx(ctx.ROOT / "data" / "input", "Який сирий файл?", yes)
    if Path(src).name.startswith("~$"):
        raise SystemExit("тимчасовий файл Excel (~$...) ігнорується")
    if ctx.looks_like_gold(src):
        _gold_error(src, proj)
    out = Path(output) if output else ctx.default_output(proj, src)
    if not yes and output is None and sys.stdin.isatty():
        import questionary
        if not questionary.confirm(f"Записати у {out}?", default=True).ask():
            raise SystemExit(130)
    try:
        summary = pipe(proj, src, str(out), llm_provider="none",
                       use_cache=ctx.use_cache() and not no_cache)
    except ValueError as e:
        raise SystemExit(
            f"Помилка контракту файлу: {e}\n"
            "Перевірте source.yaml або що це саме сирий файл цього профілю."
        ) from e
    if _want_json(typer_ctx):
        console.print(json.dumps(summary, ensure_ascii=False, default=str))
    else:
        _traffic(summary)
        console.print(f"\nЗаписано: {out}")
        console.print("Далі: відкрий review_queue")
        console.print(f"      або  adn review apply --reviewed {out} --dry-run")


@app.command("learn")
def learn(
    typer_ctx: typer.Context,
    input: Path = typer.Option(..., "--input", "-i"),
    output: Optional[Path] = typer.Option(None, "--output", "-o"),
    project: Optional[str] = typer.Option(None, "--project"),
    provider: str = typer.Option("vertex", "--provider", help="vertex | mock"),
    no_cache: bool = typer.Option(False, "--no-cache"),
):
    """Окреме навчання (LLM). Не для здачі місяця. Пише aliases_llm.csv."""
    from normalizer.pipeline import run as pipe
    proj = ctx.resolve_project(project)
    out = Path(output) if output else ctx.default_output(proj, str(input))
    summary = pipe(proj, str(input), str(out), llm_provider=provider,
                   use_cache=ctx.use_cache() and not no_cache)
    if _want_json(typer_ctx):
        console.print(json.dumps(summary, ensure_ascii=False, default=str))
        return
    _traffic(summary)
    console.print("Далі: перегляньте dict/aliases_llm.csv, потім adn dict build")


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


@app.command("eval")
def eval_cmd(
    gold: Optional[Path] = typer.Option(None, "--gold"),
    gold_sheet: Optional[str] = typer.Option(None, "--gold-sheet"),
    pred: Optional[Path] = typer.Option(None, "--pred"),
    month: Optional[int] = typer.Option(None, "--month"),
    include_production: bool = typer.Option(False, "--include-production"),
    yes: bool = typer.Option(False, "--yes"),
):
    """Оцінка проти еталону: декларації / позиції / назва."""
    from tools.evaluate import evaluate, print_report
    if not gold or not gold_sheet or not pred:
        if yes:
            raise SystemExit("потрібні --gold, --gold-sheet і --pred")
        import questionary
        gold = gold or Path(questionary.path("Еталонний xlsx").ask() or "")
        gold_sheet = gold_sheet or questionary.text("Аркуш еталону").ask()
        pred = pred or Path(questionary.path("Вивід конвеєра").ask() or "")
        if not gold or not gold_sheet or not pred:
            raise SystemExit(130)
    if month is None:
        if yes:
            raise SystemExit("потрібен --month")
        import questionary
        raw = questionary.text("Місяць (1–12)").ask()
        if not raw:
            raise SystemExit(130)
        month = int(raw)
    print_report(evaluate(str(gold), gold_sheet, str(pred), month, include_production))


@app.command("profile")
def profile_cmd(
    input: Path = typer.Option(..., "--input", "-i"),
    project: Optional[str] = typer.Option(None, "--project"),
    description_col: Optional[str] = typer.Option(None, "--description-col"),
    hs_col: Optional[str] = typer.Option(None, "--hs-col"),
    export_clusters: Optional[Path] = typer.Option(None, "--export-clusters"),
    clusters: int = typer.Option(300, "--clusters"),
):
    """Розвідка масиву: скільки унікальних формулювань."""
    argv = ["--input", str(input), "--clusters", str(clusters)]
    pid = project or ctx.default_project()
    if pid:
        argv += ["--project", ctx.resolve_project(project) if project else pid]
    if description_col:
        argv += ["--description-col", description_col]
    if hs_col:
        argv += ["--hs-col", hs_col]
    if export_clusters:
        argv += ["--export-clusters", str(export_clusters)]
    from tools import profile_input
    profile_input.main(argv)


@app.command("doctor")
def doctor(project: Optional[str] = typer.Option(None, "--project")):
    """Оточення і профіль. Токен не друкує."""
    from normalizer.env import get
    console.print(f"adn {__version__}")
    console.print(f"Python : {sys.version.split()[0]}")
    env_p = ctx.default_project()
    console.print(f"ADN_PROJECT / NORMALIZER_PROJECT : {env_p or 'не задано'}")
    console.print(f"Ключ/проєкт GCP задано : {'так' if get('GOOGLE_CLOUD_PROJECT') else 'ні'}")
    console.print("Секрет LLM — з оточення або локального .env (не з профілю ринку).")
    if project or env_p:
        path = ctx.resolve_project(project)
        errs = check_project(path)
        console.print(f"Профіль : {path}")
        if errs:
            for e in errs:
                console.print(f"  [red]• {e}[/]")
            raise SystemExit(1)
        console.print("  перевірка yaml: OK")


@review_app.command("apply")
def review_apply(
    reviewed: Optional[Path] = typer.Option(None, "--reviewed"),
    project: Optional[str] = typer.Option(None, "--project"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    yes: bool = typer.Option(False, "--yes"),
    author: Optional[str] = typer.Option(None, "--author"),
):
    """Рішення з review_queue → словник."""
    from tools.ingest_review import apply_review
    proj = ctx.resolve_project(project)
    path = str(reviewed) if reviewed else _pick_xlsx(
        ctx.ROOT / "data" / "output", "Який файл з чергою?", yes)
    apply_review(proj, path, author=author or os.environ.get("USER", "analyst"),
                 dry_run=dry_run)


@dict_app.command("build")
def dict_build(
    gold: Path = typer.Option(..., "--gold"),
    sheet: str = typer.Option(..., "--sheet", "--gold-sheet"),
    project: Optional[str] = typer.Option(None, "--project"),
):
    """Зібрати робочі csv з еталону + шари manual/mined/llm."""
    from tools.build_taxonomy import main as build_main
    proj = ctx.resolve_project(project)
    out = str(Path(proj) / "dict")
    build_main(["--source", str(gold), "--sheet", sheet, "--out", out])


@dict_app.command("mine")
def dict_mine(
    input: Optional[Path] = typer.Option(None, "--input"),
    gold: Optional[Path] = typer.Option(None, "--gold"),
    gold_sheet: Optional[str] = typer.Option(None, "--gold-sheet"),
    month: Optional[int] = typer.Option(None, "--month"),
    project: Optional[str] = typer.Option(None, "--project"),
    min_count: int = typer.Option(10, "--min-count"),
    apply: bool = typer.Option(False, "--apply"),
    yes: bool = typer.Option(False, "--yes"),
):
    """Пропозиції аліасів зі звірки сирий ↔ еталон."""
    from tools.mine_aliases import main as mine_main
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
        raw = questionary.text("Місяць (1–12)").ask()
        if not raw:
            raise SystemExit(130)
        month = int(raw)
    proj = ctx.resolve_project(project)
    argv = ["--project", proj, "--input", str(input), "--gold", str(gold),
            "--gold-sheet", gold_sheet, "--month", str(month), "--min-count", str(min_count)]
    if apply:
        argv.append("--apply")
    mine_main(argv)


@dict_app.command("import-labels")
def dict_import_labels(
    labeled: Path = typer.Option(..., "--labeled"),
    project: Optional[str] = typer.Option(None, "--project"),
    dry_run: bool = typer.Option(False, "--dry-run"),
):
    """Розмічена labeling_queue → taxonomy_manual.csv."""
    from tools.import_labels import import_labels
    import_labels(ctx.resolve_project(project), str(labeled), dry_run=dry_run)


@project_app.command("init")
def project_init(
    project_id: Optional[str] = typer.Option(None, "--id"),
    title: Optional[str] = typer.Option(None, "--title"),
    input: Optional[Path] = typer.Option(None, "--input"),
    yes: bool = typer.Option(False, "--yes"),
):
    """Діалог нового профілю (не копія теплоізоляції)."""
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
        ttl = ttl or questionary.text("Назва ринку", default=pid).ask()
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
            raw_hs = questionary.text("Коди УКТЗЕД через кому (можна порожньо)").ask() or ""
            hs = [x.strip() for x in raw_hs.split(",") if x.strip()]
            raw_k = questionary.text("Ключові слова матеріалу через кому").ask() or ""
            keys = [x.strip() for x in raw_k.split(",") if x.strip()]
    if not pid:
        raise SystemExit("потрібен --id (або інтерактивний режим без --yes)")
    dest = init_project(pid, ttl or pid, source_xlsx=xlsx, columns=cols or None,
                        sheet=sheet, hs_codes=hs, keywords=keys)
    console.print(f"Створено {dest}")
    nxt = "Далі: adn project check" + (f" --input {xlsx}" if xlsx else "")
    console.print(nxt)


@project_app.command("check")
def project_check(
    project: Optional[str] = typer.Option(None, "--project"),
    input: Optional[Path] = typer.Option(None, "--input"),
):
    """Валідація yaml і колонок файлу."""
    path = ctx.resolve_project(project)
    errs = check_project(path, str(input) if input else None)
    if errs:
        for e in errs:
            console.print(f"[red]• {e}[/]")
        raise SystemExit(1)
    console.print("OK")


@project_app.command("migrate")
def project_migrate(project: Optional[str] = typer.Option(None, "--project")):
    """Дописати project.yaml schema_version=2, якщо немає."""
    import yaml
    path = Path(ctx.resolve_project(project))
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
