"""Інтерактивні діалоги: стрілки, «так/ні», поле вводу, підказка клавіш; запасний режим без терміналу."""

from __future__ import annotations

import io
from collections.abc import Iterator
from pathlib import Path

import polars as pl
import pytest
import typer
from conftest import FakeLLM  # noqa: F401  (fixtures of the suite)
from readchar import key
from rich.console import Console
from typer.testing import CliRunner

from adn import cli, dialogs, onboarding
from adn.dialogs import Option
from adn.steps import StepResult
from adn.tables import write_table
from adn.workspace import init_workspace

ENTER = key.ENTER
runner = CliRunner()


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch):
    """Справжній термінал зі скриптованими натисканнями; повертає буфер виводу."""
    stream = io.StringIO()
    monkeypatch.setattr(dialogs, "console", Console(file=stream, force_terminal=True, width=90))
    monkeypatch.setattr(dialogs, "interactive", lambda: True)

    def press(*pressed: str) -> io.StringIO:
        feed: Iterator[str] = iter(pressed)
        monkeypatch.setattr(dialogs, "_read_key", lambda: next(feed))
        return stream

    return press


# ── select ───────────────────────────────────────────────────────────────────────────────


def test_select_moves_with_arrows_and_confirms(keys) -> None:
    keys(key.DOWN, key.DOWN, key.UP, ENTER)
    assert dialogs.select("Вибір", ["a", "b", "c"]) == 1


def test_select_wraps_around_both_ways(keys) -> None:
    keys(key.UP, ENTER)
    assert dialogs.select("Вибір", ["a", "b", "c"]) == 2
    keys(key.DOWN, ENTER)
    assert dialogs.select("Вибір", ["a", "b", "c"], default=2) == 0


def test_select_starts_on_default_and_digit_jumps(keys) -> None:
    keys(ENTER)
    assert dialogs.select("Вибір", ["a", "b", "c"], default=1) == 1
    keys("3", ENTER)
    assert dialogs.select("Вибір", ["a", "b", "c"]) == 2


def test_select_scrolls_long_lists_without_losing_position(keys) -> None:
    items = [f"item{i}" for i in range(25)]
    out = keys(*[key.DOWN] * 20, ENTER)
    assert dialogs.select("Вибір", items) == 20
    assert "▲ ще" in out.getvalue() and "▼ ще" in out.getvalue()


def test_select_shows_key_hints_at_the_bottom_and_option_hints(keys) -> None:
    out = keys(ENTER)
    dialogs.select("Файл", [Option("raw.xlsx", "пояснення біля пункту")], note="Папка data/input/")
    text = out.getvalue()
    assert "↑↓" in text and "Enter" in text and "Ctrl+C" in text
    assert "пояснення біля пункту" in text and "Папка data/input/" in text
    assert text.index("Enter") > text.index("raw.xlsx")  # підказка клавіш нижче пунктів


def test_select_leaves_a_one_line_record_of_the_answer(keys) -> None:
    out = keys(key.DOWN, ENTER)
    dialogs.select("Конфіг ринку", ["a.yaml", "b.yaml"])
    assert "✔" in out.getvalue().splitlines()[-1] and "b.yaml" in out.getvalue().splitlines()[-1]


# ── confirm ──────────────────────────────────────────────────────────────────────────────


def test_confirm_enter_keeps_default(keys) -> None:
    keys(ENTER)
    assert dialogs.confirm("Так чи ні?") is True
    keys(ENTER)
    assert dialogs.confirm("Так чи ні?", default=False) is False


def test_confirm_arrows_toggle(keys) -> None:
    keys(key.RIGHT, ENTER)
    assert dialogs.confirm("Так чи ні?") is False
    keys(key.LEFT, ENTER)
    assert dialogs.confirm("Так чи ні?", default=False) is True


@pytest.mark.parametrize(
    ("pressed", "expected"),
    [("y", True), ("т", True), ("Т", True), ("n", False), ("н", False), ("Н", False)],
)
def test_confirm_accepts_latin_and_ukrainian_layout_letters(keys, pressed: str, expected: bool) -> None:
    keys(pressed)
    assert dialogs.confirm("Так чи ні?", default=not expected) is expected


# ── ask ──────────────────────────────────────────────────────────────────────────────────


def test_ask_enter_accepts_suggestion(keys) -> None:
    keys(ENTER)
    assert dialogs.ask("Назва", default="Реєстр березень") == "Реєстр березень"


def test_ask_typing_replaces_suggestion_and_backspace_edits_it(keys) -> None:
    keys(*"нова", ENTER)
    assert dialogs.ask("Назва", default="стара") == "нова"
    keys(key.BACKSPACE, key.BACKSPACE, *"ий", ENTER)
    assert dialogs.ask("Назва", default="стара") == "стаий"  # Backspace переводить у редагування


def test_ask_validation_keeps_the_field_open_and_shows_the_reason(keys) -> None:
    out = keys(ENTER, *"ok", ENTER)
    value = dialogs.ask("Назва", validate=lambda v: None if v else "Введіть значення.")
    assert value == "ok" and "Введіть значення." in out.getvalue()


def test_ask_secret_is_never_printed(keys) -> None:
    out = keys(*"s3cr3t-key", ENTER)
    assert dialogs.ask("Ключ", secret=True) == "s3cr3t-key"
    assert "s3cr3t-key" not in out.getvalue() and "•" in out.getvalue()


def test_ctrl_c_aborts_instead_of_choosing(monkeypatch: pytest.MonkeyPatch, keys) -> None:
    keys()

    def interrupted() -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(dialogs, "_read_key", interrupted)
    with pytest.raises(typer.Abort):
        dialogs.select("Вибір", ["a", "b"])


# ── `adn run` повністю на клавішах ───────────────────────────────────────────────────────


def test_guided_run_end_to_end_on_keypresses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keys) -> None:
    monkeypatch.chdir(tmp_path)
    init_workspace(tmp_path)
    (tmp_path / "configs" / "m.config.yaml").write_text(
        "name: Тестовий ринок\ndescription: Опис.\nfields:\n  бренд: торгова марка\n", encoding="utf-8"
    )
    frame = pl.DataFrame({"Номенклатура товарів/послуг": ["Корм Alpha"]})
    write_table(frame, tmp_path / "data/input/raw.xlsx")
    monkeypatch.setattr(onboarding, "ensure_ready", lambda root, online=True: None)
    order: list[str] = []
    for name in ("filter", "parse"):
        monkeypatch.setattr(cli, f"_run_{name}", lambda *a, _n=name, **k: order.append(_n) or StepResult())

    # файл → конфіг → назва проєкту → «Запустити?»: усе Enter-ом, за пропозицією
    out = keys(ENTER, ENTER, ENTER, ENTER)
    runner_out = runner.invoke(cli.app, ["run"])
    assert runner_out.exit_code == 0, runner_out.output
    assert order == ["filter", "parse"]
    text = out.getvalue()
    for step in ("Файл для обробки", "Конфіг ринку", "Назва проєкту", "Запустити?"):
        assert step in text
    assert "Тестовий ринок" in text  # назва ринку з конфігу — підказка біля пункту


def test_guided_declining_on_keypress_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keys
) -> None:
    monkeypatch.chdir(tmp_path)
    init_workspace(tmp_path)
    (tmp_path / "configs" / "m.config.yaml").write_text(
        "name: М\ndescription: Опис.\nfields:\n  бренд: торгова марка\n", encoding="utf-8"
    )
    write_table(pl.DataFrame({"Номенклатура товарів/послуг": ["Корм"]}), tmp_path / "data/input/raw.xlsx")
    monkeypatch.setattr(onboarding, "ensure_ready", lambda root, online=True: None)
    monkeypatch.setattr(cli, "_run_filter", lambda *a, **k: pytest.fail("не мало запускатись"))
    keys(ENTER, ENTER, ENTER, "н")
    assert runner.invoke(cli.app, ["run"]).exit_code == 0
