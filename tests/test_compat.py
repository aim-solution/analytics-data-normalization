"""Сумісність: проєкт, створений попередньою версією ADN, продовжується новою без «Почати з нуля».

tests/fixtures/project-0.5.0 — збережені рішення проєкту (patterns, pending, include/exclude),
які записала версія 0.5.0 (main на час релізу) з її прикладом конфігу кормів. Нова версія має дати
той самий результат без жодного виклику моделі й не переписувати ці файли. Якщо формат рішень колись
зміниться, цей тест покаже, що потрібна міграція."""

from __future__ import annotations

import shutil
from pathlib import Path

import polars as pl
import pytest
from conftest import FakeLLM
from typer.testing import CliRunner

from adn import cli, workspace
from adn.tables import read_table, write_table

FIXTURE = Path(__file__).parent / "fixtures" / "project-0.5.0"
TEXTS = [
    "Корм сухий Alpha для собак 2 кг",
    "Корм вологий Beta для котів 0,4 кг",
    "Миска для собак",
    "Ласощі Alpha Dog палички 100 г",
    "Корм сухий Alpha для собак 2 кг",
    "Корм Gamma Pet для котів",  # TM — пропозиція на review, тип і вага — не вирішено
]
# Результат 0.5.0: id, include, TM, призначення, тип, вага
EXPECTED = [
    (1, True, "Alpha", "собака", "сухий", "2 кг"),
    (2, True, "Beta", "кіт", "вологий", "0.4 кг"),
    (3, False, None, None, None, None),
    (4, True, "Alpha", "собака", "сухий", "0.1 кг"),
    (5, True, "Alpha", "собака", "сухий", "2 кг"),
    (6, True, None, "кіт", None, None),
]


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: Path) -> pl.DataFrame:
    monkeypatch.chdir(tmp_path)
    project = tmp_path / "data" / "output" / "p"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns("*.config.yaml"))
    write_table(
        pl.DataFrame({"id": range(1, len(TEXTS) + 1), "Номенклатура товарів/послуг": TEXTS}),
        tmp_path / "data" / "input" / "raw.xlsx",
    )
    no_model = FakeLLM(lambda row, prompt: pytest.fail(f"виклик моделі не потрібен: {row}"))
    monkeypatch.setattr(cli, "_llm", lambda command: no_model)
    out = "data/output/p/p_result.xlsx"
    for args in (
        ["pdv", "filter", "p", "-c", str(config), "-f", "data/input/raw.xlsx", "-o", out],
        ["pdv", "parse", "p", "-c", str(config), "-f", out],
    ):
        result = CliRunner().invoke(cli.app, [*args, "--max-calls", "0"])
        assert result.exit_code == 0, result.output
    return read_table(tmp_path / out)


def test_project_of_the_previous_version_gives_the_same_result_without_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _run(tmp_path, monkeypatch, FIXTURE / "pet-feed.config.yaml")
    assert frame.columns[2:] == ["include", "TM", "призначення", "тип", "вага"]
    assert frame.drop("Номенклатура товарів/послуг").rows() == EXPECTED
    for name in ("patterns.yml", "pending.yml", "include_patterns.yml", "exclude_patterns.yml"):
        # ADN пише файли рішень текстом: на Windows — з \r\n, як і 0.5.0 там; порівнюємо вміст.
        saved = (tmp_path / "data" / "output" / "p" / name).read_bytes().replace(b"\r\n", b"\n")
        assert saved == (FIXTURE / name).read_bytes(), f"{name} переписано — потрібна міграція?"


def test_previous_project_with_the_new_example_config_keeps_its_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Аналітик перейшов на новий приклад конфігу (вага — вимір): рішення ті самі, але колонка
    ваги тепер «вага (кг)» і числова — це варто сказати в нотатках релізу."""
    example = workspace._templates() / "configs" / "examples" / "pdv" / "pet-feed.config.yaml"
    config = tmp_path / "pet-feed.config.yaml"
    config.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    frame = _run(tmp_path, monkeypatch, config)
    assert frame.columns[-1] == "вага (кг)" and frame["вага (кг)"].dtype.is_numeric()
    assert frame["вага (кг)"].to_list() == [2, 0.4, None, 0.1, 2, None]
    assert frame.drop("Номенклатура товарів/послуг", "вага (кг)").rows() == [row[:-1] for row in EXPECTED]
