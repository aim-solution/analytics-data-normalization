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
    is_monitoring_source,
    overlay_source_template,
    propose_schema_with_llm,
    scan_gold_dataset,
    select_keep_columns,
)
from adn.market import MarketError, draft_yaml, load_market
from adn.merge import MergeError, merge_workbooks
from adn.parse import Summary, load_fixes, run
from adn.read import guess_description, guess_hs, peek_headers
from adn.source import resolve_source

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


def _validate_xlsx(path: Path) -> None:
    if path.suffix.lower() != ".xlsx" and not str(path).endswith(".xlsx"):
        _fail(f"потрібен файл .xlsx: {path.name}")
    if path.name.startswith("~$"):
        _fail("це тимчасовий файл Excel, закрийте книгу і вкажіть оригінал")


def _print_sync_yaml(report) -> None:
    from collections import Counter

    reasons = Counter(s.reason for s in report.skipped)
    skip_bit = ""
    if reasons:
        skip_bit = " (" + ", ".join(f"{k}: {v}" for k, v in reasons.most_common()) + ")"
    if report.added_count:
        bits = ", ".join(f"{a.field}: {a.alias}" for a in report.added[:5])
        extra = "…" if report.added_count > 5 else ""
        console.print(
            f"yaml     : +{report.added_count} "
            f"{_alias_word(report.added_count)} ({bits}{extra}), "
            f"пропущено {report.skipped_count}{skip_bit}"
        )
    else:
        console.print(f"yaml     : без змін, пропущено {report.skipped_count}{skip_bit}")


def _print_parse_summary(title: str, market_path: Path, file_name: str, summary: Summary, *, no_llm: bool, llm) -> None:
    console.print(f"[bold]{title}[/bold]  ({market_path})")
    console.print(f"файл     : {file_name}")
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


@app.command("parse")
def parse_cmd(
    inputs: list[Path] = typer.Argument(..., exists=True, readable=True, help="сирий xlsx (можна кілька файлів)"),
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
    """Розібрати колонку опису. Кілька файлів — parse кожного і зшити в --output."""
    load_env()
    for path in inputs:
        _validate_xlsx(path)
    first = inputs[0]

    if not market.exists():
        if len(inputs) > 1:
            _fail("спочатку створіть ринок (adn init) — чернетка пишеться лише з одного файла")
        try:
            from adn.read import find_largest_sheet
            best_sheet, _ = find_largest_sheet(first)
            sheet_name, headers, sample_rows = peek_headers(first, best_sheet)
        except Exception:  # noqa: BLE001
            try:
                sheet_name, headers, sample_rows = peek_headers(first, 0)
            except Exception as e:  # noqa: BLE001
                _fail(f"не вдалося прочитати шапку файла: {e}")
        src = resolve_source(headers)
        desc = src.description or guess_description(headers, sample_rows) or (
            headers[0] if headers else "Опис"
        )
        hs = src.hs_code or guess_hs(headers)
        market.parent.mkdir(parents=True, exist_ok=True)
        market.write_text(
            draft_yaml(
                title=market.stem,
                sheet=sheet_name,
                description=str(desc),
                hs_code=hs,
                keep=src.keep,
                split=src.split,
            ),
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
    if len(inputs) > 1 and output is None:
        _fail("кілька вхідних файлів потребують --output")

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
        _print_sync_yaml(report)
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

    if len(inputs) == 1:
        try:
            summary = run(
                first, m,
                clusters=clusters,
                sample=sample,
                llm=llm,
                fixes=fix_map,
                output=output,
            )
        except (MarketError, RuntimeError, ValueError) as e:
            _fail(str(e))
        _print_parse_summary(m.title, m.path, first.name, summary, no_llm=no_llm, llm=llm)
        return

    import tempfile

    part_paths: list[Path] = []
    with tempfile.TemporaryDirectory(prefix="adn-parse-") as tmp:
        tmp_dir = Path(tmp)
        for i, path in enumerate(inputs, start=1):
            part_out = tmp_dir / f"part{i}.xlsx"
            try:
                summary = run(
                    path, m,
                    clusters=clusters,
                    sample=sample,
                    llm=llm,
                    fixes=fix_map,
                    output=part_out,
                )
            except (MarketError, RuntimeError, ValueError) as e:
                _fail(f"{path.name}: {e}")
            _print_parse_summary(m.title, m.path, path.name, summary, no_llm=no_llm, llm=llm)
            part_paths.append(part_out)
        try:
            merged = merge_workbooks(part_paths, output)
        except MergeError as e:
            _fail(str(e))
    console.print(
        f"[green]✓ Зшито {merged.files} файли:[/green] {merged.output}\n"
        f"  result: {merged.result_rows:,} рядків   "
        f"unique: {merged.unique_rows:,} кластерів   "
        f"out_of_market: {merged.dropped_groups:,} груп"
    )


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

    src = resolve_source(headers)
    desc_guess = src.description or guess_description(headers, sample)
    hs_guess = src.hs_code or guess_hs(headers)
    if src.kind != "unknown" and src.missing_required:
        console.print(
            "[yellow]Попередження: у файлі немає канонічних колонок шаблону: "
            + ", ".join(src.missing_required)
            + f" (шаблон: {src.label}).[/yellow]"
        )
    if src.kind != "unknown" and not desc_guess:
        _fail(f"немає колонки опису «{src.template.description if src.template else ''}»")
    desc_guess = desc_guess or (headers[0] if headers else "Опис")
    monitoring = is_monitoring_source(headers)

    detected_mode, markup_cols = detect_dataset_mode(headers, sample, desc_guess, hs_guess)
    if gold:
        mode = "gold"
        mode_desc = "--gold (примусово)"
    elif raw:
        mode = "raw"
        mode_desc = "--raw (примусово)"
    elif monitoring:
        mode = "raw"
        mode_desc = "автоматично (моніторинговий файл, не накладна/ВМД)"
    else:
        mode = detected_mode
        if mode == "gold":
            mode_desc = f"автоматично (знайдено {len(markup_cols)} колонок розмітки)"
        else:
            mode_desc = "автоматично (розмітка відсутня, сирий документ)"

    if gold and not markup_cols:
        console.print("[yellow]Попередження: у файлі не виявлено стандартних колонок розмітки аналітика.[/yellow]")
    if monitoring:
        console.print(
            "[yellow]Попередження: шапка схожа на зібраний моніторинг, не на податкову накладну "
            "і не на митну декларацію. ADN розрахований на сирий реєстр (опис + код).[/yellow]"
        )
    if mode == "raw" and src.kind != "unknown" and src.missing_keep:
        console.print(
            "[yellow]Попередження: у файлі немає колонок keep шаблону: "
            + ", ".join(src.missing_keep)
            + ".[/yellow]"
        )

    is_customs = src.split if src.kind != "unknown" else is_customs_source(headers, desc_guess)
    if src.kind != "unknown":
        source_name = src.label
    elif monitoring:
        source_name = "Моніторинговий файл (не ПДВ і не ВМД)"
    elif is_customs:
        source_name = "Митні декларації (Імпорт/Експорт)"
    else:
        source_name = "Податкові накладні (ПДВ / ЄРПН)"

    console.print(f"[bold]Аналіз файлу:[/bold] {input.name} (аркуш: {sheet_name})")
    console.print(f"  Джерело : [cyan]{source_name}[/cyan] (split: {'true' if is_customs else 'false'})")
    if src.kind != "unknown":
        console.print(
            f"  Шаблон  : [cyan]{src.kind}[/cyan] "
            f"(опис: {src.template.description if src.template else '—'})"
        )
    console.print(
        f"  Режим   : [bold green]{'Еталон (Gold)' if mode == 'gold' else 'Сирий файл (Raw)'}[/bold green] [{mode_desc}]"
    )

    if mode == "gold":
        proposal = propose_schema_with_llm(headers, sample, sheet_name, llm=llm)
        if src.kind != "unknown":
            omitted_keep = overlay_source_template(proposal, src)
        else:
            short_keep, omitted_keep = select_keep_columns(proposal.keep)
            proposal.keep = short_keep
        console.print(f"  Опис товару : [cyan]{proposal.description}[/cyan]")
        console.print(f"  Код УКТЗЕД  : [cyan]{proposal.hs_code or 'не знайдено'}[/cyan]")
        console.print(f"  Сирі колонки: {len(proposal.keep)} полів у keep"
                      + (f" (пропущено {len(omitted_keep)} технічних)" if omitted_keep else ""))
        console.print(f"  Еталонні поля ({len(proposal.fields)}):")
        for f in proposal.fields:
            console.print(f"    • {f.name} → [bold green]{f.kind}[/bold green]")

        console.print("  [dim]Сканування всього датасету для витягу брендів та кодів...[/dim]")
        try:
            bootstrap_data = scan_gold_dataset(input, proposal)
        except Exception as e:  # noqa: BLE001
            _fail(f"помилка сканування датасету: {e}")
        bootstrap_data.keep_omitted = omitted_keep
    else:
        if src.kind != "unknown":
            keep_cols = list(src.keep)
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
                split=is_customs,
                canonical_keep=src.kind != "unknown",
            )
        except Exception as e:  # noqa: BLE001
            _fail(f"помилка формування схеми: {e}")

        console.print(
            f"  Сирі колонки: {len(bootstrap_data.proposal.keep)} полів у keep"
            + (
                f" (пропущено {len(bootstrap_data.keep_omitted)} технічних)"
                if bootstrap_data.keep_omitted else ""
            )
        )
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

    try:
        load_market(output)
        console.print("  yaml     : читається, parse зможе стартувати")
    except MarketError as e:
        console.print(f"[yellow]  yaml записано, але parse його не прочитає: {e}[/yellow]")
    if not bootstrap_data.include:
        console.print("[yellow]  include порожній: parse не відсіє рядки за словами опису.[/yellow]")
    for warn in bootstrap_data.warnings:
        console.print(f"[yellow]  {warn}[/yellow]")

    console.print(
        "\n[bold yellow]Наступні кроки:[/bold yellow]\n"
        f"1. Відкрийте [bold]{output}[/bold] та перевірте include, hs_codes і keep.\n"
        "2. За потреби допишіть keywords / known у fields.\n"
        f"3. Запустіть розбір: [bold]adn parse <файл.xlsx> -m {output} --no-llm[/bold]"
    )


def _run_merge(files: list[Path], output: Path) -> None:
    if len(files) < 2:
        _fail("потрібно щонайменше два файли")
    try:
        summary = merge_workbooks(files, output)
    except MergeError as e:
        _fail(str(e))
    console.print(
        f"[green]✓ Зшито {summary.files} файли:[/green] {summary.output}\n"
        f"  result: {summary.result_rows:,} рядків   "
        f"unique: {summary.unique_rows:,} кластерів   "
        f"out_of_market: {summary.dropped_groups:,} груп"
    )


@app.command("merge")
def merge_cmd(
    files: list[Path] = typer.Argument(..., exists=True, readable=True, help="виходи adn parse (xlsx)"),
    output: Path = typer.Option(..., "--output", "-o", help="шлях зібраного xlsx"),
):
    """Зшити кілька виходів parse в один файл (result / unique / out_of_market)."""
    _run_merge(files, output)


@app.command("glue", hidden=True)
def glue_cmd(
    files: list[Path] = typer.Argument(..., exists=True, readable=True, help="виходи adn parse (xlsx)"),
    output: Path = typer.Option(..., "--output", "-o", help="шлях зібраного xlsx"),
):
    """Аліас merge."""
    _run_merge(files, output)


@app.callback()
def _root(version: bool = typer.Option(False, "--version", help="версія пакета")):
    if version:
        console.print(__version__)
        raise typer.Exit(0)
