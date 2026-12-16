"""Те, що їде в поставку (приклади, документація, лаунчери), узгоджене з кодом."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import typer.main
import yaml
from typer.testing import CliRunner

from adn import cli
from adn.config import RESERVED_COLUMNS, MarketConfig, load_config
from adn.workspace import init_workspace

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "src" / "adn" / "templates"
runner = CliRunner()


def test_every_bundled_config_is_valid_and_has_fields() -> None:
    configs = sorted((TEMPLATES / "configs").rglob("*.yaml"))
    assert configs
    for path in configs:
        assert load_config(path, require_fields=True).fields, path


@pytest.mark.parametrize("source", ["pdv", "customs"])
def test_two_examples_per_source(source: str) -> None:
    assert len(list((TEMPLATES / "configs" / "examples" / source).glob("*.yaml"))) == 2


def test_generic_example_shows_every_field_kind() -> None:
    market = load_config(TEMPLATES / "configs" / "examples" / "generic-annotated.config.yaml")
    kinds = {(s.is_measure, s.is_closed, bool(s.hint)) for s in market.field_specs()}
    assert (False, False, True) in kinds  # вільний текст з підказкою
    assert (False, True, False) in kinds  # перелік
    assert (False, True, True) in kinds  # перелік з підказкою
    assert (True, False, True) in kinds  # вимір


def test_example_headers_point_to_existing_docs_and_commands() -> None:
    for path in (TEMPLATES / "configs").rglob("*.yaml"):
        text = path.read_text(encoding="utf-8")
        assert "docs/config-guide.md" in text and "adn check-config" in text
        assert "examples/" not in text.split("name:")[0].replace("configs/examples/", "")


def test_config_guide_lists_every_reserved_column_and_the_ai_prompt() -> None:
    guide = (TEMPLATES / "docs" / "config-guide.md").read_text(encoding="utf-8")
    for column in RESERVED_COLUMNS:
        assert column in guide, f"посібник не згадує зарезервовану колонку {column}"
    assert "Запит для асистента" in guide and "type: measure" in guide


def test_config_guide_example_of_a_derived_field_is_a_valid_config() -> None:
    """Приклад `from` у посібнику — робочий: асистент і аналітик копіюють його як є."""
    guide = (TEMPLATES / "docs" / "config-guide.md").read_text(encoding="utf-8")
    [snippet] = [block for block in guide.split("```yaml")[1:] if "from: розміри" in block]
    fields = yaml.safe_load("fields:\n" + snippet.split("```")[0])["fields"]
    market = MarketConfig.model_validate({"name": "A", "description": "B", "fields": fields})
    [derived] = [spec for spec in market.field_specs() if spec.is_derived]
    assert derived.source == "розміри" and derived.is_measure


def test_docs_mention_only_commands_that_exist() -> None:
    names = set(typer.main.get_command(cli.app).commands)  # type: ignore[attr-defined]
    for doc in ("cheatsheet.md", "config-guide.md"):
        text = (TEMPLATES / "docs" / doc).read_text(encoding="utf-8")
        for mentioned in re.findall(r"`adn ([a-z-]+)", text):
            assert mentioned in names, f"{doc}: команди `adn {mentioned}` не існує"
    cheat = (TEMPLATES / "docs" / "cheatsheet.md").read_text(encoding="utf-8")
    for command in ("run", "setup", "doctor", "check-config", "init"):
        assert f"adn {command}" in cheat


def test_cheatsheet_paths_match_what_init_creates(tmp_path: Path) -> None:
    init_workspace(tmp_path)
    for rel in ("data/input", "data/output", "configs/examples", "docs/cheatsheet.md", ".env"):
        assert (tmp_path / rel).exists(), rel
    cheat = (TEMPLATES / "docs" / "cheatsheet.md").read_text(encoding="utf-8")
    for rel in ("configs/", "data/input/", "docs/", ".env", "start.command", "start.bat"):
        assert rel in cheat


def test_init_creates_docs_and_examples_tree(tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["init", str(tmp_path)])
    assert result.exit_code == 0, result.output
    for rel in (
        "configs/examples/pdv/pet-feed.config.yaml",
        "configs/examples/customs/advertising-sheets.config.yaml",
        "docs/cheatsheet.md",
        "docs/config-guide.md",
    ):
        assert (tmp_path / rel).is_file(), rel


def test_launchers_are_safe_to_ship() -> None:
    bat = (ROOT / "packaging" / "start.bat").read_bytes()
    bat.decode("ascii")  # cmd і кодування: лише ASCII, увесь текст для користувача виводить adn
    assert b"chcp 65001" in bat and b"adn.exe run" in bat and b"Unblock-File" in bat
    command = (ROOT / "packaging" / "start.command").read_text(encoding="utf-8")
    assert command.startswith("#!/bin/bash")
    assert "com.apple.quarantine" in command and "./adn run" in command and "exec " in command
    # біт виконання береться з індексу git: на Windows файлова система його не має
    staged = subprocess.run(
        ["git", "ls-files", "--stage", "packaging/start.command"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    ).stdout
    if staged:
        assert staged.startswith("100755"), "start.command без прав на запуск (git update-index --chmod=+x)"
