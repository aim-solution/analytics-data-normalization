"""Одна команда: adn parse <файл.xlsx> --market markets/<ринок>.yaml"""
from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console

from adn import __version__
from adn.env import load_env
from adn.market import MarketError, draft_yaml, load_market
from adn.parse import load_fixes, run
from adn.read import guess_description, guess_hs, peek_headers

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Розбір товарних описів за полем номенклатури.",
)
console = Console()


def _fail(msg: str, code: int = 2):
    console.print(f"[red]{msg}[/red]")
    raise typer.Exit(code)


@app.command("parse")
def parse_cmd(
    input: Path = typer.Argument(..., exists=True, readable=True, help="сирий xlsx"),
    market: Path = typer.Option(..., "--market", "-m", help="файл ринку yaml"),
    clusters: int = typer.Option(300, "--clusters", help="скільки найбільших кластерів віддати в LLM"),
    sample: int | None = typer.Option(None, "--sample", help="розібрати лише N найбільших кластерів"),
    no_llm: bool = typer.Option(False, "--no-llm", help="тільки правила й ключові слова"),
    fixes: Path | None = typer.Option(None, "--fixes", help="попередній вихід.xlsx, аркуш unique"),
    output: Path | None = typer.Option(None, "--output", "-o", help="шлях xlsx"),
):
    """Розібрати колонку опису. Результат — один xlsx (result / unique / out_of_market)."""
    load_env()
    if not str(input).endswith(".xlsx") and input.suffix.lower() != ".xlsx":
        _fail("потрібен файл .xlsx")
    if input.name.startswith("~$"):
        _fail("це тимчасовий файл Excel, закрийте книгу і вкажіть оригінал")

    if not market.exists():
        try:
            sheet_name, headers, sample_rows = peek_headers(input, 0)
        except Exception as e:  # noqa: BLE001
            _fail(f"не вдалося прочитати шапку файла: {e}")
        desc = guess_description(headers, sample_rows) or (headers[0] if headers else "Опис")
        hs = guess_hs(headers)
        market.parent.mkdir(parents=True, exist_ok=True)
        market.write_text(
            draft_yaml(title=market.stem, sheet=sheet_name, description=str(desc), hs_code=hs),
            encoding="utf-8",
        )
        console.print(f"Чернетка ринку: {market}")
        console.print("Заповніть market.hs_codes / include і fields, тоді повторіть команду.")
        raise typer.Exit(0)

    try:
        m = load_market(market)
    except MarketError as e:
        _fail(str(e))

    fix_map = None
    if fixes:
        if not fixes.exists():
            _fail(f"немає файла правок: {fixes}")
        try:
            fix_map = load_fixes(fixes, m)
        except Exception as e:  # noqa: BLE001
            _fail(f"не вдалося прочитати правки: {e}")

    llm = None
    if no_llm:
        from adn.llm import NoopLLM
        llm = NoopLLM()
    else:
        try:
            from adn.llm import get_llm
            llm = get_llm()
        except RuntimeError as e:
            console.print(f"[yellow]{e} Продовжую без LLM.[/yellow]")
            from adn.llm import NoopLLM
            llm = NoopLLM()

    try:
        summary = run(
            input, m,
            clusters=clusters,
            sample=sample,
            llm=llm,
            fixes=fix_map,
            output=output,
        )
    except (MarketError, RuntimeError, ValueError) as e:
        _fail(str(e))

    console.print(f"[bold]{m.title}[/bold]  ({m.path})")
    console.print(f"файл     : {input.name}")
    console.print(
        f"рядків   : {summary.rows}   ринок: {summary.in_market}   поза: {summary.out_of_market}"
    )
    console.print(f"текстів  : {summary.texts}   кластерів: {summary.clusters}")
    if not no_llm and llm and getattr(llm, "name", "none") != "none":
        console.print(
            f"LLM      : {summary.llm_clusters} кластерів = "
            f"{summary.llm_coverage:.1%} рядків, {summary.llm_calls} викликів"
        )
    else:
        console.print("LLM      : вимкнено")
    phases = "  ".join(f"{k} {v:.1f}с" for k, v in summary.phases.items())
    console.print(f"час      : {phases}")
    console.print(f"запис    : {summary.output}  ({summary.result_rows} рядків result)")


@app.callback()
def _root(version: bool = typer.Option(False, "--version", help="версія пакета")):
    if version:
        console.print(__version__)
        raise typer.Exit(0)
