"""Одна команда: adn parse <файл> -m <ринок>."""
from __future__ import annotations

from pathlib import Path
from typing import Any, NoReturn

import typer
from rich.console import Console
from rich.markup import escape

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

INPUT_DIR = Path("data/input")
MARKET_DIR = Path("markets")
OUTPUT_DIR = Path("data/output")


def _fail(msg: str, code: int = 2) -> NoReturn:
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


def _is_bare(path: Path) -> bool:
    return path.parent == Path(".")


def _with_ext(path: Path, ext: str) -> Path | None:
    if path.suffix:
        return None
    return path.with_suffix(ext)


def _first_existing(paths: list[Path]) -> Path | None:
    seen: set[Path] = set()
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        if path.exists():
            return path
    return None


def _resolve_xlsx(raw: Path) -> Path:
    """Ім'я без папки шукається в data/input. Повний шлях лишається як є."""
    raw = Path(raw)
    candidates = [raw]
    extra = _with_ext(raw, ".xlsx")
    if extra is not None:
        candidates.append(extra)
    if _is_bare(raw):
        candidates.append(INPUT_DIR / raw.name)
        if extra is not None:
            candidates.append(INPUT_DIR / extra.name)
    found = _first_existing(candidates)
    if found is None:
        _fail(f"немає файла: {raw}")
    return found


def _resolve_market(raw: Path) -> Path:
    """Ім'я без папки шукається в markets/. Якщо файлу ще немає — чернетка ляже туди ж."""
    raw = Path(raw)
    candidates = [raw]
    extra = _with_ext(raw, ".yaml")
    if extra is not None:
        candidates.append(extra)
    if _is_bare(raw):
        candidates.append(MARKET_DIR / raw.name)
        if extra is not None:
            candidates.append(MARKET_DIR / extra.name)
    found = _first_existing(candidates)
    if found is not None:
        return found
    if _is_bare(raw):
        name = raw.name if raw.suffix.lower() in {".yaml", ".yml"} else f"{raw.name}.yaml"
        return MARKET_DIR / name
    return extra or raw


def _is_interactive() -> bool:
    """Чи можна ставити користувачу запитання в терміналі."""
    import sys

    return bool(sys.stdin and sys.stdin.isatty())


def _resolve_init_output(raw: Path) -> Path:
    """-o my-market пише markets/my-market.yaml. Шлях із папкою не чіпаємо."""
    raw = Path(raw)
    if _is_bare(raw):
        name = raw.name if raw.suffix.lower() in {".yaml", ".yml"} else f"{raw.name}.yaml"
        return MARKET_DIR / name
    return _with_ext(raw, ".yaml") or raw


def _resolve_fixes(raw: Path, market_id: str) -> Path:
    """latest — найновіший xlsx у data/output/<ринок>/. Ім'я шукається там само, потім у data/output/."""
    raw = Path(raw)
    if raw.name == "latest":
        folder = OUTPUT_DIR / market_id
        if not folder.is_dir():
            _fail(f"немає каталогу виходів: {folder}")
        files = [p for p in folder.glob("*.xlsx") if not p.name.startswith("~$")]
        if not files:
            _fail(f"у {folder} немає xlsx для --fixes latest")
        return max(files, key=lambda p: p.stat().st_mtime)
    candidates = [raw]
    extra = _with_ext(raw, ".xlsx")
    if extra is not None:
        candidates.append(extra)
    if _is_bare(raw):
        scoped = OUTPUT_DIR / market_id
        candidates.append(scoped / raw.name)
        candidates.append(OUTPUT_DIR / raw.name)
        if extra is not None:
            candidates.append(scoped / extra.name)
            candidates.append(OUTPUT_DIR / extra.name)
    found = _first_existing(candidates)
    if found is None:
        _fail(f"немає файла правок: {raw}")
    return found


def _display_path(path: Path) -> str:
    """Відносний шлях у лапках і клікабельне посилання. Без штучного переносу посередині імені."""
    path = Path(path)
    resolved = path.resolve()
    try:
        shown = resolved.relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        shown = path.as_posix()
    escaped_shown = escape(shown)
    # На Windows термінали (Windows Terminal / PowerShell / cmd) при відкритті OSC 8 посилання,
    # якщо подвійні лапки знаходяться всередині тегу [link], намагаються запустити або відкрити
    # файл включно із символами лапок у назві шляху ("file.xlsx"), що викликає системну
    # помилку Windows: "The system cannot find the file specified".
    # Тому лапки виносяться за межі тегу лінка: "[link=file://...]шлях[/link]".
    return f'"[link={resolved.as_uri()}]{escaped_shown}[/link]"'


def _market_arg(path: Path) -> str:
    try:
        rel = path.resolve().relative_to((Path.cwd() / MARKET_DIR).resolve())
    except ValueError:
        return path.as_posix()
    if rel.parent == Path("."):
        return path.stem
    return rel.as_posix()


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


def _resolve_llm(use_llm: bool):
    """Без --llm модель не чіпаємо, навіть якщо в .env стоїть vertex."""
    from adn.llm import NoopLLM, get_llm

    if not use_llm:
        return NoopLLM()
    try:
        llm = get_llm()
    except RuntimeError as e:
        _fail(str(e))
    if getattr(llm, "name", "none") in {"none", "noop", None}:
        _fail("для --llm задайте LLM_PROVIDER=vertex у .env")
    return llm


def _print_parse_summary(title: str, market_path: Path, file_name: str, summary: Summary, *, llm) -> None:
    console.print(
        f"[bold]{title}[/bold]  ({_display_path(market_path)})",
        soft_wrap=True,
        highlight=False,
    )
    console.print(f"файл     : {file_name}")
    console.print(
        f"рядків   : {summary.rows}   ринок: {summary.in_market}   поза: {summary.out_of_market}"
    )
    console.print(f"текстів  : {summary.texts}   кластерів: {summary.clusters}")
    if llm and getattr(llm, "name", "none") != "none":
        console.print(
            f"LLM      : {summary.llm_clusters} кластерів = "
            f"{summary.llm_coverage:.1%} рядків, {summary.llm_calls} викликів"
        )
        if hasattr(llm, "tracker") and llm.tracker.requests > 0:
            console.print(f"         витрати: {llm.tracker.summary()}")
    else:
        console.print("LLM      : вимкнено")
    phases = "  ".join(f"{k} {v:.1f}с" for k, v in summary.phases.items())
    console.print(f"час      : {phases}")
    console.print(
        f"запис    : {_display_path(summary.output)}  ({summary.result_rows} рядків result)",
        soft_wrap=True,
        highlight=False,
    )


@app.command("parse")
def parse_cmd(
    inputs: list[Path] = typer.Argument(
        ..., help="сирий xlsx: ім'я з data/input або шлях (можна кілька)"
    ),
    market: Path = typer.Option(
        ..., "--market", "-m", help="ринок: ім'я з markets/ або шлях yaml"
    ),
    clusters: int = typer.Option(300, "--clusters", help="скільки найбільших кластерів віддати в LLM"),
    sample: int | None = typer.Option(None, "--sample", help="розібрати лише N найбільших кластерів"),
    use_llm: bool = typer.Option(False, "--llm", help="увімкнути LLM для порожніх полів (інакше лише правила)"),
    fixes: Path | None = typer.Option(
        None, "--fixes", help="попередній вихід: шлях, ім'я з data/output/<ринок>/ або latest"
    ),
    sync_yaml: bool = typer.Option(
        False, "--sync-yaml", help="разом із --fixes: дописати нові аліаси брендів у yaml ринку"
    ),
    output: Path | None = typer.Option(None, "--output", "-o", help="шлях xlsx"),
):
    """Розібрати колонку опису. Кілька файлів — parse кожного і зшити в --output."""
    load_env()
    inputs = [_resolve_xlsx(path) for path in inputs]
    for path in inputs:
        _validate_xlsx(path)
    market = _resolve_market(market)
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
        console.print(
            f"Чернетка ринку: {_display_path(market)} (аркуш: {sheet_name})",
            soft_wrap=True,
            highlight=False,
        )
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
        fixes = _resolve_fixes(fixes, m.id)
        try:
            fix_map = load_fixes(fixes, m)
        except Exception as e:  # noqa: BLE001
            _fail(f"не вдалося прочитати правки: {e}")

    llm = _resolve_llm(use_llm)

    if sync_yaml:
        from adn.sync_yaml import sync_market_yaml
        try:
            report = sync_market_yaml(m, fix_map or {}, llm=llm)
        except (OSError, ValueError) as e:
            _fail(f"не вдалося оновити yaml ринку: {e}")
        _print_sync_yaml(report)
        try:
            m = load_market(market)
        except MarketError as e:
            _fail(str(e))

    if use_llm and clusters > 300:
        console.print(
            f"[yellow]Увага: вказано --clusters {clusters}. Для контролю витрат рекомендується використовувати 300 або менше.[/yellow]"
        )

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
        _print_parse_summary(m.title, m.path, first.name, summary, llm=llm)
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
            _print_parse_summary(m.title, m.path, path.name, summary, llm=llm)
            part_paths.append(part_out)
        try:
            merged = merge_workbooks(part_paths, output)
        except MergeError as e:
            _fail(str(e))
    console.print(
        f"[green]✓ Зшито {merged.files} файли:[/green] {_display_path(merged.output)}",
        soft_wrap=True,
        highlight=False,
    )
    console.print(
        f"  result: {merged.result_rows:,} рядків   "
        f"unique: {merged.unique_rows:,} кластерів   "
        f"out_of_market: {merged.dropped_groups:,} груп"
    )


@app.command("init")
def init_cmd(
    input: Path = typer.Argument(..., help="еталон або сирий xlsx: ім'я з data/input або шлях"),
    output: Path = typer.Option(
        ..., "--output", "-o", help="ім'я ринку (markets/<id>.yaml) або шлях"
    ),
    sheet: str | None = typer.Option(None, "--sheet", "-s", help="назва або індекс аркуша (за замовчуванням найбільший)"),
    raw: bool = typer.Option(False, "--raw", help="примусово режим сирого файлу (без розмітки аналітика)"),
    gold: bool = typer.Option(False, "--gold", help="примусово режим еталону (з розміткою аналітика)"),
    use_llm: bool = typer.Option(False, "--llm", help="запропонувати схему через LLM; без прапорця — евристика"),
    fields: str | None = typer.Option(None, "--fields", help="підказка для категоріальних полів через кому, наприклад: Category, Kind"),
    prompt: str | None = typer.Option(
        None, "--prompt", "-p", help="фокус/промпт для звуження межі ринку (ключове слово цільового товару з опису)"
    ),
    include: str | None = typer.Option(
        None, "--include", help="примусовий regex для фільтрації include"
    ),
    exclude: str | None = typer.Option(
        None, "--exclude", help="примусовий regex для фільтрації exclude"
    ),
):
    """Створити ринок .yaml з файлу (автоматично розпізнає еталон або сирий файл)."""
    load_env()
    input = _resolve_xlsx(input)
    _validate_xlsx(input)
    output = _resolve_init_output(output)
    if raw and gold:
        _fail("не можна одночасно вказувати --raw та --gold")

    fields_hint = [f.strip() for f in fields.split(",") if f.strip()] if fields else None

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

    llm = _resolve_llm(use_llm) if use_llm else None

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

    if llm and getattr(llm, "name", "none") != "none":
        from adn.llm import estimate_cost
        est_p = 3800 if mode == "gold" else 3000
        est_c = 700 if mode == "gold" else 800
        est_calls = 3 if mode == "gold" else 2
        cost = estimate_cost(est_p, est_c)
        cost_str = f" (~${cost:.4f})" if cost > 0 else ""
        model_name = getattr(llm, "model", getattr(llm, "name", "vertex"))
        console.print(
            f"  [cyan]Оцінка LLM ({model_name}):[/cyan] ~{est_p:,} prompt + ~{est_c:,} output токенів "
            f"({est_calls} виклики){cost_str}"
        )

    if not prompt and include is None:
        if _is_interactive():
            console.print("\n[bold cyan]Межа ринку (scope):[/bold cyan]")
            console.print(
                "[dim]Введіть одне-два ключові слова цільового товару з опису "
                "(через пробіл) або Enter, щоб ADN визначив межу сам:[/dim]"
            )
            prompt = typer.prompt("Фокус ринку", default="", show_default=False).strip() or None
        else:
            console.print(
                "[dim]Фокус ринку не задано й діалог недоступний (не інтерактивний термінал). "
                "Передайте --prompt \"слово\" або --include \"regex\", щоб звузити межу.[/dim]"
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

        console.print("  [dim]Сканування всього датасету для витягу брендів, кодів і межі ринку...[/dim]")
        try:
            bootstrap_data = scan_gold_dataset(
                input,
                proposal,
                llm=llm,
                scope_prompt=prompt,
                include_override=include,
                exclude_override=exclude,
            )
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
                fields_hint=fields_hint,
                scope_prompt=prompt,
                include_override=include,
                exclude_override=exclude,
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
            f"[green]✓ Згенеровано ринок:[/green] {_display_path(output)} "
            f"(рядків: {bootstrap_data.rows_scanned:,}, розмічених: {bootstrap_data.positive_rows:,})",
            soft_wrap=True,
            highlight=False,
        )
        if bootstrap_data.hs_codes:
            console.print(f"  Коди УКТЗЕД: {', '.join(bootstrap_data.hs_codes)}")
        if bootstrap_data.include:
            console.print(f"  Рекомендований include: [cyan]{bootstrap_data.include}[/cyan]", soft_wrap=True)
        if bootstrap_data.exclude:
            console.print(f"  Рекомендований exclude: [cyan]{bootstrap_data.exclude}[/cyan]", soft_wrap=True)
        for f in bootstrap_data.fields:
            if f.kind == "brand":
                console.print(f"  Брендів у '{f.name}': {len(f.known)} торгових марок з аліасами")
            elif f.kind == "values":
                bits = [f"{len(f.values)} унікальних варіантів"]
                if f.keywords:
                    bits.append(f"keywords: {len(f.keywords)}")
                if f.default not in (None, ""):
                    bits.append(f"default: {f.default}")
                console.print(f"  Значень у '{f.name}': {', '.join(bits)}")
                if f.keyword_note:
                    console.print(f"    [dim]{f.keyword_note}[/dim]")
    else:
        console.print(
            f"[green]✓ Створено конфігурацію ринку:[/green] {_display_path(output)} (режим: сирий файл)",
            soft_wrap=True,
            highlight=False,
        )
        if bootstrap_data.hs_codes:
            console.print(f"  Виявлені коди УКТЗЕД: {', '.join(bootstrap_data.hs_codes)}")
        if bootstrap_data.include:
            console.print(f"  Рекомендований include: [cyan]{bootstrap_data.include}[/cyan]")
        if bootstrap_data.exclude:
            console.print(f"  Рекомендований exclude: [cyan]{bootstrap_data.exclude}[/cyan]")

    try:
        load_market(output)
        console.print("  yaml     : читається, parse зможе стартувати")
    except MarketError as e:
        console.print(f"[yellow]  yaml записано, але parse його не прочитає: {e}[/yellow]")
    if not bootstrap_data.include:
        console.print("[yellow]  include порожній: parse не відсіє рядки за словами опису.[/yellow]")
    for warn in bootstrap_data.warnings:
        console.print(f"[yellow]  {warn}[/yellow]")
    llm_error = getattr(llm, "last_error", None)
    if llm_error:
        console.print(
            f"[red]  LLM не відповів ({llm_error}). Результат отримано без моделі: "
            "перевірте доступ і повторіть з --llm.[/red]"
        )
    if llm and hasattr(llm, "tracker") and llm.tracker.requests > 0:
        console.print(f"  [dim]LLM витрати: {llm.tracker.summary()}[/dim]")

    console.print(
        "\n[bold yellow]Наступні кроки:[/bold yellow]\n"
        f"1. Відкрийте {_display_path(output)} та перевірте include, hs_codes і keep.\n"
        "2. Перевірте keywords і known у fields; прогалини допишіть вручну.\n"
        f"3. Запустіть розбір: [bold]adn parse <файл> -m {_market_arg(output)}[/bold]",
        soft_wrap=True,
        highlight=False,
    )


def _run_merge(files: list[Path], output: Path) -> None:
    if len(files) < 2:
        _fail("потрібно щонайменше два файли")
    try:
        summary = merge_workbooks(files, output)
    except MergeError as e:
        _fail(str(e))
    console.print(
        f"[green]✓ Зшито {summary.files} файли:[/green] {_display_path(summary.output)}",
        soft_wrap=True,
        highlight=False,
    )
    console.print(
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
