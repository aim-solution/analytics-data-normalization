"""Діалоги терміналу: вибір стрілками, «так/ні» і поле вводу з підказкою клавіш унизу.

Без справжнього терміналу (канал, тести, перенаправлений ввід) діалоги працюють як прості запити
з номерами: сценарій `adn run` можна підставити через stdin.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import readchar
import typer
from readchar import key
from rich.console import Group
from rich.live import Live
from rich.markup import escape
from rich.text import Text

from adn.ui import console

MAX_VISIBLE = 8
DONE_WIDTH = 18  # ширина назви в рядку-підсумку «✔ назва  відповідь»
ENTER = {key.ENTER, "\r", "\n"}
BACKSPACE = {key.BACKSPACE, "\x08"}
YES = {"y", "Y", "т", "Т"}
NO = {"n", "N", "н", "Н"}

_read_key = readchar.readkey  # підміна в тестах


@dataclass(frozen=True)
class Option:
    label: str
    hint: str = ""  # пояснення біля пункту, приглушене


def interactive() -> bool:
    """Чи є справжній термінал, у якому працюють стрілки."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _hints(*pairs: tuple[str, str]) -> Text:
    text = Text()
    for i, (keys, what) in enumerate(pairs):
        if i:
            text.append("   ")
        text.append(keys, style="bold")
        text.append(f" {what}", style="dim")
    return text


def _frame(title: str, note: str | None, body: list[Text], hints: Text) -> Group:
    head = Text("? ", style="bold cyan") + Text(title, style="bold")
    parts: list[Text] = [head]
    if note:
        parts.append(Text(f"  {note}", style="dim"))
    parts += body
    parts += [Text(" "), hints]
    return Group(*parts)


def _read() -> str:
    try:
        return _read_key()
    except KeyboardInterrupt:
        raise typer.Abort() from None


def done(title: str, answer: str, *, ok: bool = True) -> None:
    mark = "[green]✔[/]" if ok else "[yellow]•[/]"
    console.print(f"{mark} [dim]{escape(title):<{DONE_WIDTH}}[/] [bold]{escape(answer)}[/]")


def _live(first: Group) -> Live:
    return Live(first, console=console, auto_refresh=False, transient=True)


# ── вибір зі списку ──────────────────────────────────────────────────────────────────────


def select(
    title: str,
    options: Sequence[Option | str],
    *,
    default: int = 0,
    note: str | None = None,
) -> int:
    """Пункт списку: ↑/↓ й Enter. Повертає індекс (з нуля)."""
    items = [o if isinstance(o, Option) else Option(o) for o in options]
    if not interactive():
        return _select_plain(title, items, default, note)

    cursor = min(max(default, 0), len(items) - 1)
    top = 0

    def render() -> Group:
        nonlocal top
        top = min(max(top, cursor - MAX_VISIBLE + 1), cursor) if len(items) > MAX_VISIBLE else 0
        window = items[top : top + MAX_VISIBLE]
        body: list[Text] = []
        if top > 0:
            body.append(Text(f"    ▲ ще {top}", style="dim"))
        for offset, item in enumerate(window):
            current = top + offset == cursor
            line = Text()
            line.append("  ❯ " if current else "    ", style="bold cyan")
            line.append(item.label, style="bold cyan" if current else None)
            if item.hint:
                line.append(f"  {item.hint}", style="dim")
            body.append(line)
        below = len(items) - top - len(window)
        if below > 0:
            body.append(Text(f"    ▼ ще {below}", style="dim"))
        hints = _hints(("↑↓", "вибір"), ("Enter", "підтвердити"), ("Ctrl+C", "вийти"))
        return _frame(title, note, body, hints)

    with _live(render()) as live:
        while True:
            pressed = _read()
            if pressed in ENTER:
                break
            if pressed == key.UP:
                cursor = (cursor - 1) % len(items)
            elif pressed == key.DOWN:
                cursor = (cursor + 1) % len(items)
            elif pressed.isdigit() and 1 <= int(pressed) <= min(len(items), 9):
                cursor = int(pressed) - 1
            live.update(render(), refresh=True)
    done(title, items[cursor].label)
    return cursor


def _select_plain(title: str, items: list[Option], default: int, note: str | None) -> int:
    console.print(f"\n[bold]{title}[/]")
    if note:
        console.print(f"[dim]{note}[/]")
    for i, item in enumerate(items, 1):
        hint = f"  [dim]{item.hint}[/]" if item.hint else ""
        console.print(f"  {i}. {item.label}{hint}")
    while True:
        raw = typer.prompt("Номер", default=str(default + 1)).strip()
        if raw.isdigit() and 1 <= int(raw) <= len(items):
            return int(raw) - 1
        console.print(f"[yellow]Введіть номер від 1 до {len(items)}.[/]")


# ── так / ні ─────────────────────────────────────────────────────────────────────────────


def confirm(question: str, *, default: bool = True, note: str | None = None) -> bool:
    """Так/Ні: ←/→ і Enter, або Т / Н."""
    if not interactive():
        if note:
            console.print(f"[dim]{note}[/]")
        return typer.confirm(question, default=default)

    answer = default

    def render() -> Group:
        line = Text("  ")
        for value, label in ((True, "Так"), (False, "Ні")):
            style = "bold black on cyan" if answer is value else "dim"
            line.append(f" {label} ", style=style)
            line.append("  ")
        hints = _hints(("←→", "вибір"), ("Т / Н", "так / ні"), ("Enter", "підтвердити"), ("Ctrl+C", "вийти"))
        return _frame(question, note, [line], hints)

    with _live(render()) as live:
        while True:
            pressed = _read()
            if pressed in ENTER:
                break
            if pressed in YES:
                answer = True
                break
            if pressed in NO:
                answer = False
                break
            if pressed in (key.LEFT, key.RIGHT, key.UP, key.DOWN, key.TAB, " "):
                answer = not answer
            live.update(render(), refresh=True)
    done(question, "Так" if answer else "Ні")
    return answer


# ── текстове поле ────────────────────────────────────────────────────────────────────────


def ask(
    question: str,
    *,
    default: str = "",
    secret: bool = False,
    note: str | None = None,
    validate: Callable[[str], str | None] | None = None,
) -> str:
    """Рядок тексту. Підказане значення замінюється першим символом; Backspace його редагує.

    `validate` повертає текст помилки або None: поле лишається відкритим, поки значення не пройде.
    """
    if not interactive():
        return _ask_plain(question, default, secret, note, validate)

    buffer = default
    fresh = bool(default)  # перший друкований символ замінює підказку
    error = ""

    def render() -> Group:
        shown = "•" * len(buffer) if secret else buffer
        line = Text()
        line.append("  ❯ ", style="bold cyan")
        line.append(shown, style="reverse" if fresh and shown else "bold")
        line.append("▌", style="cyan")
        body = [line]
        if error:
            body.append(Text(f"  {error}", style="yellow"))
        parts = [("Enter", "підтвердити"), ("Backspace", "стерти"), ("Ctrl+C", "вийти")]
        if fresh:
            parts.insert(0, ("друк", "замінити підказку"))
        return _frame(question, note, body, _hints(*parts))

    with _live(render()) as live:
        while True:
            pressed = _read()
            if pressed in ENTER:
                error = (validate(buffer.strip()) if validate else None) or ""
                if not error:
                    break
            elif pressed in BACKSPACE:
                buffer, fresh, error = buffer[:-1], False, ""
            elif len(pressed) == 1 and pressed.isprintable():
                buffer = pressed if fresh else buffer + pressed
                fresh, error = False, ""
            live.update(render(), refresh=True)
    value = buffer.strip()
    done(question, "•" * len(value) if secret else value)
    return value


def _ask_plain(
    question: str,
    default: str,
    secret: bool,
    note: str | None,
    validate: Callable[[str], str | None] | None,
) -> str:
    if note:
        console.print(f"[dim]{note}[/]")
    while True:
        value = typer.prompt(question, default=default, hide_input=secret, show_default=bool(default)).strip()
        problem = validate(value) if validate else None
        if not problem:
            return value
        console.print(f"[yellow]{problem}[/]")
