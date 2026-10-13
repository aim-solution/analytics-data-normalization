"""Одна команда: adn parse <файл.xlsx> --market markets/<ринок>.yaml"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from adn import __version__
from adn.env import load_env
from adn.init_market import (
    bootstrap_raw_dataset,
    detect_dataset_mode,
    dump_market_yaml,
    is_customs_source,
    propose_schema_with_llm,
    scan_gold_dataset,
)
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


def _alias_word(n: int) -> str:
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        return "аліас"
    if n10 in {2, 3, 4} and n100 not in {12, 13, 14}:
        return "аліаси"
    return "аліасів"


@app.command("parse")
def parse_cmd(
    input: Path = typer.Argument(..., exists=True, readable=True, help="сирий xlsx"),
    market: Path = typer.Option(..., "--market", "-m", help="файл ринку yaml"),
    clusters: int = typer.Option(300, "--clusters", help="скільки найбільших кластерів віддати в LLM"),
    sample: int | None = typer.Option(None, "--sample", help="розібрати лише N найбільших кластерів"),
    no_llm: bool = typer.Option(False, "--no-llm", help="тільки правила й ключові слова"),
    fixes: Path | None = typer.Option(None, "--fixes", help="попередній вихід.xlsx, аркуш unique"),
    sync_yaml: bool = typer.Option(
        False, "--sync-yaml", help="разом із --fixes: дописати нові аліаси брендів у yaml ринку"
    ),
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
            from adn.read import find_largest_sheet
            best_sheet, _ = find_largest_sheet(input)
            sheet_name, headers, sample_rows = peek_headers(input, best_sheet)
        except Exception:  # noqa: BLE001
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
        console.print(f"Чернетка ринку: {market} (аркуш: {sheet_name})")
        console.print("Заповніть market.hs_codes / include і fields, тоді повторіть команду.")
        raise typer.Exit(0)

    try:
        m = load_market(market)
    except MarketError as e:
        _fail(str(e))

    if sync_yaml and not fixes:
        _fail("--sync-yaml потребує --fixes з попереднім виходом.xlsx")

    fix_map = None
    if fixes:
        if not fixes.exists():
            _fail(f"немає файла правок: {fixes}")
        try:
            fix_map = load_fixes(fixes, m)
        except Exception as e:  # noqa: BLE001
            _fail(f"не вдалося прочитати правки: {e}")

    if sync_yaml:
        from adn.sync_yaml import sync_market_yaml
        try:
            report = sync_market_yaml(m, fix_map or {})
        except (OSError, ValueError) as e:
            _fail(f"не вдалося оновити yaml ринку: {e}")
        if report.added_count:
            bits = ", ".join(f"{a.field}: {a.alias}" for a in report.added[:5])
            extra = "…" if report.added_count > 5 else ""
            console.print(
                f"yaml     : +{report.added_count} "
                f"{_alias_word(report.added_count)} ({bits}{extra}), "
                f"пропущено {report.skipped_count}"
            )
        else:
            console.print(f"yaml     : без змін, пропущено {report.skipped_count}")
        try:
            m = load_market(market)
        except MarketError as e:
            _fail(str(e))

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


@app.command("init")
def init_cmd(
    input: Path = typer.Argument(..., exists=True, readable=True, help="еталонний або сирий xlsx"),
    output: Path = typer.Option(..., "--output", "-o", help="шлях для збереження markets/<id>.yaml"),
    sheet: str | None = typer.Option(None, "--sheet", "-s", help="назва або індекс аркуша (за замовчуванням найбільший)"),
    raw: bool = typer.Option(False, "--raw", help="примусово режим сирого файлу (без розмітки аналітика)"),
    gold: bool = typer.Option(False, "--gold", help="примусово режим еталону (з розміткою аналітика)"),
    no_llm: bool = typer.Option(False, "--no-llm", help="не викликати LLM для детекції схеми, використати евристику"),
):
    """Створити ринок .yaml з файлу (автоматично розпізнає еталон або сирий файл)."""
    load_env()
    if not str(input).endswith(".xlsx") and input.suffix.lower() != ".xlsx":
        _fail("потрібен файл .xlsx")
    if input.name.startswith("~$"):
        _fail("це тимчасовий файл Excel, закрийте книгу і вкажіть оригінал")
    if raw and gold:
        _fail("не можна одночасно вказувати --raw та --gold")

    sheet_arg: Any = 0
    auto_sheet = False
    sheet_total_rows = 0
    if sheet is not None:
        try:
            sheet_arg = int(sheet)
        except ValueError:
            sheet_arg = sheet
    else:
        try:
            from adn.read import find_largest_sheet
            largest_sheet, total_rows = find_largest_sheet(input)
            sheet_arg = largest_sheet
            auto_sheet = True
            sheet_total_rows = total_rows
        except Exception:  # noqa: BLE001
            sheet_arg = 0

    try:
        sheet_name, headers, sample = peek_headers(input, sheet=sheet_arg, sample_rows=20)
    except Exception as e:  # noqa: BLE001
        _fail(f"не вдалося прочитати шапку файла: {e}")

    if auto_sheet:
        console.print(
            f"[yellow]Аркуш не вказано: автоматично обрано аркуш з найбільшим обсягом даних "
            f"'{sheet_name}' ({sheet_total_rows:,} рядків).[/yellow]\n"
            f"[dim](Щоб обрати інший аркуш, передайте: --sheet \"{sheet_name}\")[/dim]\n"
        )

    llm = None
    if not no_llm:
        try:
            from adn.llm import get_llm
            llm = get_llm()
        except RuntimeError as e:
            console.print(f"[yellow]{e} Використовую евристику схеми.[/yellow]")

    desc_guess = guess_description(headers, sample) or (headers[0] if headers else "Опис")
    hs_guess = guess_hs(headers)

    detected_mode, markup_cols = detect_dataset_mode(headers, sample, desc_guess, hs_guess)
    if gold:
        mode = "gold"
        mode_desc = "--gold (примусово)"
    elif raw:
        mode = "raw"
        mode_desc = "--raw (примусово)"
    else:
        mode = detected_mode
        if mode == "gold":
            mode_desc = f"автоматично (знайдено {len(markup_cols)} колонок розмітки)"
        else:
            mode_desc = "автоматично (розмітка відсутня, сирий документ)"

    if gold and not markup_cols:
        console.print("[yellow]Попередження: у файлі не виявлено стандартних колонок розмітки аналітика.[/yellow]")

    is_customs = is_customs_source(headers, desc_guess)
    source_name = "Митні декларації (Імпорт/Експорт)" if is_customs else "Податкові накладні (ПДВ / ЄРПН)"

    console.print(f"[bold]Аналіз файлу:[/bold] {input.name} (аркуш: {sheet_name})")
    console.print(f"  Джерело : [cyan]{source_name}[/cyan] (split: {'true' if is_customs else 'false'})")
    console.print(
        f"  Режим   : [bold green]{'Еталон (Gold)' if mode == 'gold' else 'Сирий файл (Raw)'}[/bold green] [{mode_desc}]"
    )

    if mode == "gold":
        proposal = propose_schema_with_llm(headers, sample, sheet_name, llm=llm)
        console.print(f"  Опис товару : [cyan]{proposal.description}[/cyan]")
        console.print(f"  Код УКТЗЕД  : [cyan]{proposal.hs_code or 'не знайдено'}[/cyan]")
        console.print(f"  Сирі колонки: {len(proposal.keep)} полів збережено в keep")
        console.print(f"  Еталонні поля ({len(proposal.fields)}):")
        for f in proposal.fields:
            console.print(f"    • {f.name} → [bold green]{f.kind}[/bold green]")

        console.print("  [dim]Сканування всього датасету для витягу брендів та кодів...[/dim]")
        try:
            bootstrap_data = scan_gold_dataset(input, proposal)
        except Exception as e:  # noqa: BLE001
            _fail(f"помилка сканування датасету: {e}")
    else:
        keep_cols = [h for h in headers if h not in {desc_guess, hs_guess}]
        sample_descs = []
        if desc_guess in headers:
            d_idx = headers.index(desc_guess)
            for r in sample:
                if d_idx < len(r) and r[d_idx]:
                    s = str(r[d_idx]).strip()
                    if s and s not in sample_descs:
                        sample_descs.append(s)

        console.print(f"  Опис товару : [cyan]{desc_guess}[/cyan]")
        console.print(f"  Код УКТЗЕД  : [cyan]{hs_guess or 'не знайдено'}[/cyan]")
        console.print(f"  Сирі колонки: {len(keep_cols)} полів збережено в keep")
        console.print("  [dim]Формування рекомендованих полів для нормалізації...[/dim]")

        try:
            bootstrap_data = bootstrap_raw_dataset(
                input,
                sheet=sheet_name,
                description=desc_guess,
                hs_code=hs_guess,
                keep=keep_cols,
                sample_descriptions=sample_descs,
                llm=llm,
            )
        except Exception as e:  # noqa: BLE001
            _fail(f"помилка формування схеми: {e}")

        console.print(f"  Рекомендовані поля ({len(bootstrap_data.fields)}):")
        for f in bootstrap_data.fields:
            console.print(f"    • {f.name} → [bold green]{f.kind}[/bold green]")

    output.parent.mkdir(parents=True, exist_ok=True)
    yaml_content = dump_market_yaml(bootstrap_data)
    output.write_text(yaml_content, encoding="utf-8")

    if mode == "gold":
        console.print(
            f"[green]✓ Згенеровано ринок:[/green] {output} "
            f"(рядків: {bootstrap_data.rows_scanned:,}, розмічених: {bootstrap_data.positive_rows:,})"
        )
        if bootstrap_data.hs_codes:
            console.print(f"  Коди УКТЗЕД: {', '.join(bootstrap_data.hs_codes)}")
        for f in bootstrap_data.fields:
            if f.kind == "brand":
                console.print(f"  Брендів у '{f.name}': {len(f.known)} торгових марок з аліасами")
            elif f.kind == "values":
                console.print(f"  Значень у '{f.name}': {len(f.values)} унікальних варіантів")
    else:
        console.print(
            f"[green]✓ Створено конфігурацію ринку:[/green] {output} (режим: сирий файл)"
        )
        if bootstrap_data.hs_codes:
            console.print(f"  Виявлені коди УКТЗЕД: {', '.join(bootstrap_data.hs_codes)}")
        if bootstrap_data.include:
            console.print(f"  Рекомендований include: [cyan]{bootstrap_data.include}[/cyan]")

    console.print(
        "\n[bold yellow]Наступні кроки:[/bold yellow]\n"
        f"1. Відкрийте [bold]{output}[/bold] та перевірте налаштування полів.\n"
        "2. Заповніть/перевірте рядок [bold]market.include[/bold] характерними словами товару.\n"
        f"3. Запустіть розбір: [bold]adn parse <файл.xlsx> -m {output} --no-llm[/bold]"
    )


@app.callback()
def _root(version: bool = typer.Option(False, "--version", help="версія пакета")):
    if version:
        console.print(__version__)
        raise typer.Exit(0)
