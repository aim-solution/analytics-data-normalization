"""Rich-виведення: прогрес циклу, рядки кроків, підсумкові таблиці."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from rich.console import Console
from rich.markup import escape
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

from adn.engine import StepCallback, StepEvent
from adn.filtering import FilterStats
from adn.llm import LLMClient
from adn.parsing import FieldStats

console = Console()
err_console = Console(stderr=True)

_KIND_STYLE = {
    "include": ("green", "+ include"),
    "exclude": ("red", "− exclude"),
    "value": ("cyan", "◆ value"),
    "fallback": ("yellow", "≈ exact"),
    "failed": ("bold red", "✗ failed"),
}
_PATTERN_WIDTH = 80


def fail(message: str) -> None:
    err_console.print(f"[bold red]Помилка:[/] {escape(message)}")


def n(value: int) -> str:
    return f"{value:,}".replace(",", " ")


@contextmanager
def step_progress(initial_task: str) -> Iterator[StepCallback]:
    """Прогрес-бар за кількістю закритих рядків + рядок на кожен крок циклу."""
    progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold]{task.description}"),
        BarColumn(bar_width=None),
        MofNCompleteColumn(),
        TextColumn("рядків"),
        TimeElapsedColumn(),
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
    head = f"[{style}]{label:<10}[/]"
    if event.kind == "failed":
        return f"{head} [dim]{escape(event.task)}[/] {escape(event.note)}"
    value = ""
    if event.kind in {"value", "fallback"} and event.value is not None:
        shown = event.value if event.value else "∅"
        value = f" → [bold]{escape(shown)}[/]"
    task = "" if event.kind in {"include", "exclude"} else f" [dim]{escape(event.task)}[/]"
    line = (
        f"{head}{task}{value}  [dim]{n(event.rows)} рядків / {n(event.uniques)} унік.[/]  {escape(pattern)}"
    )
    return line + (f"\n           [yellow]{escape(event.note)}[/]" if event.note else "")


def print_usage(llm: LLMClient) -> None:
    u = llm.usage
    if u.calls == 0:
        console.print("[dim]LLM: викликів не було[/]")
        return
    thinking = f" (+{n(u.thinking_tokens)} роздуми)" if u.thinking_tokens else ""
    cached = f", кеш {n(u.cached_tokens)}" if u.cached_tokens else ""
    console.print(
        f"[dim]LLM {escape(llm.model)}: {n(u.calls)} викликів · вхід {n(u.input_tokens)}{cached} · "
        f"вихід {n(u.output_tokens)}{thinking} токенів · {u.seconds:.0f} с · "
        f"[/][bold]≈ ${llm.cost():.4f}[/]"
    )


def print_filter_stats(stats: FilterStats) -> None:
    table = Table(title="remove-redundant", title_justify="left", show_header=False)
    table.add_column(style="dim")
    table.add_column(justify="right")
    table.add_row("рядків у файлі", n(stats.rows))
    table.add_row("унікальних описів", n(stats.uniques))
    table.add_row("[green]include = true[/]", n(stats.included))
    table.add_row("[red]include = false[/]", n(stats.excluded))
    if stats.blank:
        table.add_row("  з них порожніх описів", n(stats.blank))
    table.add_row(
        "include-патернів / exclude-патернів", f"{n(stats.include_patterns)} / {n(stats.exclude_patterns)}"
    )
    if stats.undecided:
        table.add_row("[yellow]не вирішено (порожня клітинка)[/]", n(stats.undecided))
    console.print(table)


def print_parse_stats(scope_rows: int, stats: list[FieldStats]) -> None:
    table = Table(title=f"parse · у роботі {n(scope_rows)} рядків", title_justify="left")
    table.add_column("характеристика")
    table.add_column("заповнено", justify="right", style="green")
    table.add_column("значення немає", justify="right", style="dim")
    table.add_column("не вирішено", justify="right", style="yellow")
    table.add_column("патернів", justify="right")
    for s in stats:
        undecided = n(s.undecided) if s.undecided else "—"
        table.add_row(s.name, n(s.filled), n(s.empty), undecided, n(s.patterns))
    console.print(table)
