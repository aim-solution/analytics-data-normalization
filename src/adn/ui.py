"""Rich-виведення: прогрес циклу, рядки кроків, підсумкові таблиці."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

from rich.console import Console
from rich.markup import escape
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    ProgressColumn,
    SpinnerColumn,
    Task,
    TextColumn,
)
from rich.table import Table
from rich.text import Text

from adn.engine import StepCallback, StepEvent
from adn.filtering import FilterStats
from adn.llm import LLMClient
from adn.parsing import FieldStats
from adn.splitting import SplitStats

console = Console()
err_console = Console(stderr=True)

_KIND_STYLE = {
    "include": ("green", "+ include"),
    "exclude": ("red", "− exclude"),
    "fallback": ("yellow", "≈ exact"),
    "split": ("magenta", "✂ split"),
    "failed": ("bold red", "✗ failed"),
    # parse
    "pattern": ("cyan", "◆ патерн"),  # загальний патерн: значення всім рядкам, де він збігся
    "exact": ("cyan", "◇ рядок"),  # значення лише цього рядка
    "null": ("dim", "∅ немає"),  # модель: характеристики в рядку немає (лише цей рядок)
    "unresolved": ("yellow", "✗ не вирішено"),  # жодна відповідь не пройшла перевірку; спитаємо знову
}
_PATTERN_WIDTH = 80
_LABEL_WIDTH = 13
_INDENT = " " * (_LABEL_WIDTH + 1)


def fail(message: str) -> None:
    err_console.print(f"[bold red]Помилка:[/] {escape(message)}")


def n(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def rows_word(count: int) -> str:
    """1 рядок, 2 рядки, 5 рядків, 21 рядок."""
    if count % 10 == 1 and count % 100 != 11:
        return "рядок"
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return "рядки"
    return "рядків"


def clock(seconds: float) -> str:
    """Тривалість для таймера: 0:07, 12:34, 1:02:03."""
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def duration(seconds: float) -> str:
    """Тривалість для підсумку: 0.4 с, 42 с, 3 хв 05 с, 1 год 02 хв."""
    if seconds < 10:
        return f"{seconds:.1f} с"
    total = round(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} год {minutes:02d} хв"
    if minutes:
        return f"{minutes} хв {secs:02d} с"
    return f"{secs} с"


class _WallClockColumn(ProgressColumn):
    """Час від старту команди. Вбудований TimeElapsedColumn зупиняється, щойно завдання
    доходить до 100%, а одне завдання прогресу проходить кілька етапів (поля parse)."""

    def __init__(self) -> None:
        super().__init__()
        self.started = time.monotonic()

    def render(self, task: Task) -> Text:
        return Text(clock(time.monotonic() - self.started), style="progress.elapsed")


@contextmanager
def step_progress(initial_task: str) -> Iterator[StepCallback]:
    """Прогрес-бар за кількістю закритих рядків + рядок на кожен крок циклу."""
    progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold]{task.description}"),
        BarColumn(bar_width=None),
        MofNCompleteColumn(),
        TextColumn("рядків"),
        _WallClockColumn(),
        console=console,
        transient=True,
    )
    task_id = progress.add_task(initial_task, total=None)

    def on_step(event: StepEvent) -> None:
        progress.update(
            task_id,
            description=event.task,
            total=event.total_rows,
            completed=event.total_rows - event.remaining_rows,
        )
        progress.console.print(_step_line(event))

    with progress:
        yield on_step


def _step_line(event: StepEvent) -> str:
    style, label = _KIND_STYLE.get(event.kind, ("white", event.kind))
    pattern = (
        event.pattern if len(event.pattern) <= _PATTERN_WIDTH else event.pattern[: _PATTERN_WIDTH - 1] + "…"
    )
    head = f"[{style}]{label:<{_LABEL_WIDTH}}[/]"
    task = "" if event.kind in {"include", "exclude", "split"} else f" [dim]{escape(event.task)}[/]"
    if event.kind == "failed":
        return f"{head}{task} {escape(event.note)}"
    line = head + task
    if event.value is not None and event.kind != "null":
        line += f" → [bold]{escape(event.value or '∅')}[/]"
    if event.rows:
        uniques = f" / {n(event.uniques)} унік." if event.uniques != event.rows else ""
        line += f"  [dim]{n(event.rows)} {rows_word(event.rows)}{uniques}[/]"
    if pattern:
        line += f"  {escape(pattern)}"
    if event.row:
        line += f"  [dim]«{escape(event.row)}»[/]"
    note_style = "yellow" if event.kind in {"unresolved", "fallback"} else "dim"
    for note in event.note.splitlines():
        line += f"\n{_INDENT}[{note_style}]{escape(note)}[/]"
    return line


def print_usage(llm: LLMClient) -> None:
    u = llm.usage
    if u.calls == 0:
        console.print("[dim]LLM: викликів не було[/]")
        return
    thinking = f" (+{n(u.thinking_tokens)} роздуми)" if u.thinking_tokens else ""
    cached = f", кеш {n(u.cached_tokens)}" if u.cached_tokens else ""
    cost = llm.cost()
    price = f" · [/][bold]≈ ${cost:.4f}[/]" if cost is not None else "[/]"
    searches = ""
    if u.searches:
        priced = getattr(getattr(llm, "settings", None), "price_search_1k", None)
        searches = f" · пошуків Google {n(u.searches)}" + (
            f" (≈ ${u.search_cost(priced):.4f} у сумі)" if priced else " (ціну LLM_PRICE_SEARCH_1K не задано)"
        )
    console.print(
        f"[dim]LLM {escape(llm.model)}: {n(u.calls)} викликів · вхід {n(u.input_tokens)}{cached} · "
        f"вихід {n(u.output_tokens)}{thinking} токенів{searches} · у LLM {duration(u.seconds)}{price}"
    )


def print_filter_stats(stats: FilterStats) -> None:
    table = Table(title="filter", title_justify="left", show_header=False)
    table.add_column(style="dim")
    table.add_column(justify="right")
    table.add_row("рядків у файлі", n(stats.rows))
    table.add_row("унікальних описів", n(stats.uniques))
    table.add_row("[green]include = true[/]", n(stats.included))
    table.add_row("[red]include = false[/]", n(stats.excluded))
    if stats.blank:
        table.add_row("  з них порожніх описів", n(stats.blank))
    if stats.outside:
        table.add_row("  з них код товару поза codes", n(stats.outside))
    table.add_row(
        "include-патернів / exclude-патернів", f"{n(stats.include_patterns)} / {n(stats.exclude_patterns)}"
    )
    if stats.exact_rows:
        table.add_row("рішень для окремих рядків (rows.yml)", n(stats.exact_rows))
    if stats.undecided:
        table.add_row("[yellow]не вирішено (порожня клітинка)[/]", n(stats.undecided))
    console.print(table)
    _warn_stale(stats.stale)


def _warn_stale(stale: int) -> None:
    if stale:
        console.print(
            f"[yellow]{n(stale)} збережених точних збігів не знаходять жодного рядка[/] — змінилась "
            "нормалізація тексту або файл. Повторіть із --fresh, щоб не питати ці рядки двічі."
        )


def print_parse_stats(scope_rows: int, stats: list[FieldStats]) -> None:
    table = Table(title=f"parse · у роботі {n(scope_rows)} рядків", title_justify="left")
    table.add_column("характеристика")
    table.add_column("заповнено", justify="right", style="green")
    table.add_column("значення немає", justify="right", style="dim")
    table.add_column("не вирішено", justify="right", style="yellow")
    table.add_column("патернів", justify="right")
    for s in stats:
        # Пропозиції на review — окремо: це не збій і не ліміт, рішення за аналітиком.
        parts = [n(s.undecided)] if s.undecided else []
        if s.waiting:
            parts.append(f"{n(s.waiting)} на review")
        table.add_row(s.name, n(s.filled), n(s.empty), " + ".join(parts) or "—", n(s.patterns))
    console.print(table)
    _warn_stale(sum(s.stale for s in stats))
    for s in stats:
        if s.dropped:
            shown = ", ".join(s.dropped[:8]) + (" …" if len(s.dropped) > 8 else "")
            console.print(
                f"[yellow]{s.name}: збережені значення, що не відповідають конфігу (перелік, одиниця), "
                f"прибрано[/] ({shown}); їхні рядки буде вирішено знову."
            )


def print_split_stats(stats: SplitStats) -> None:
    table = Table(title="split", title_justify="left", show_header=False)
    table.add_column(style="dim")
    table.add_column(justify="right")
    table.add_row("рядків у файлі", n(stats.rows))
    table.add_row("у роботі (include = true)", n(stats.scope))
    table.add_row("з кількістю в тексті (до моделі)", n(stats.candidates))
    table.add_row("[magenta]розбито на товари[/]", n(stats.split))
    table.add_row("один товар", n(stats.single))
    if stats.no_target:
        table.add_row("[red]без товарів ринку → include = false[/]", n(stats.no_target))
    if stats.failed:
        table.add_row("[yellow]не розбито (рядок цілий)[/]", n(stats.failed))
    table.add_row("[green]записів-товарів ринку[/]", n(stats.items))
    if stats.amount_column:
        table.add_row(
            f"{stats.amount_column}: до / після",
            f"{stats.amount_before:,.2f} / {stats.amount_after:,.2f}".replace(",", " "),
        )
    console.print(table)
