"""Оновлення робочої папки новою версією ADN: docs/ і configs/examples/ — файли ADN, вони
оновлюються самі; власні конфіги й дані аналітика — ні. Змінений вручну приклад не губиться."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml

from adn import __version__, workspace
from adn.workspace import STATE_FILE, init_workspace, refresh_workspace

EXAMPLE = "configs/examples/pdv/pet-feed.config.yaml"
GUIDE = "docs/cheatsheet.md"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _template(rel: str) -> str:
    return (workspace._templates() / rel).read_text(encoding="utf-8")


def _old_workspace(root: Path, monkeypatch: pytest.MonkeyPatch, **old: str) -> None:
    """Папка, створена 0.5.0: без файлу стану; файли ADN — у вигляді тієї версії."""
    init_workspace(root)
    (root / STATE_FILE).unlink()
    released = {}
    for rel, text in old.items():
        (root / rel).write_text(text, encoding="utf-8")
        released[rel] = (_sha(text),)
    monkeypatch.setattr(workspace, "RELEASED_0_5_0", released)


def test_new_workspace_records_version_and_needs_no_refresh(tmp_path: Path) -> None:
    init_workspace(tmp_path)
    state = yaml.safe_load((tmp_path / STATE_FILE).read_text(encoding="utf-8"))
    assert state["version"] == __version__ and state["files"][GUIDE] == _sha(_template(GUIDE))
    assert refresh_workspace(tmp_path) is None


def test_files_of_the_old_version_are_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = {EXAMPLE: "# приклад 0.5.0\nname: A\n", GUIDE: "# шпаргалка 0.5.0\n"}
    _old_workspace(tmp_path, monkeypatch, **old)
    own = tmp_path / "configs" / "market.config.yaml"
    own.write_text("name: мій ринок\n", encoding="utf-8")
    (tmp_path / "docs" / "config-guide.md").unlink()  # аналітик видалив — повертається

    done = refresh_workspace(tmp_path)
    assert done is not None and done.old is None and done.new == __version__
    assert sorted(done.updated) == sorted(old) and done.created == ["docs/config-guide.md"]
    assert done.moved == []
    assert (tmp_path / EXAMPLE).read_text(encoding="utf-8") == _template(EXAMPLE)
    assert (tmp_path / GUIDE).read_text(encoding="utf-8") == _template(GUIDE)
    assert own.read_text(encoding="utf-8") == "name: мій ринок\n"  # власний конфіг не чіпаємо
    assert refresh_workspace(tmp_path) is None  # другий запуск — нічого


def test_example_edited_by_hand_moves_to_own_configs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _old_workspace(tmp_path, monkeypatch, **{EXAMPLE: "# приклад 0.5.0\n"})
    edited = "# мій ринок на основі прикладу\nname: Корми\n"
    (tmp_path / EXAMPLE).write_text(edited, encoding="utf-8")
    (tmp_path / "configs" / "pet-feed.config.yaml").write_text("name: інший\n", encoding="utf-8")

    done = refresh_workspace(tmp_path)
    assert done is not None
    target = tmp_path / "configs" / "pet-feed.pdv.config.yaml"  # назва вже зайнята — з джерелом
    assert done.moved == [(EXAMPLE, "configs/pet-feed.pdv.config.yaml")]
    assert target.read_text(encoding="utf-8") == edited
    assert (tmp_path / EXAMPLE).read_text(encoding="utf-8") == _template(EXAMPLE)
    assert (tmp_path / "configs" / "pet-feed.config.yaml").read_text(encoding="utf-8") == "name: інший\n"


def test_doc_edited_by_hand_is_kept_next_to_the_new_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old_workspace(tmp_path, monkeypatch, **{GUIDE: "# шпаргалка 0.5.0\n"})
    (tmp_path / GUIDE).write_text("# мої нотатки\n", encoding="utf-8")
    done = refresh_workspace(tmp_path)
    assert done is not None and done.moved == [(GUIDE, "docs/cheatsheet.edited.md")]
    assert (tmp_path / "docs" / "cheatsheet.edited.md").read_text(encoding="utf-8") == "# мої нотатки\n"
    assert (tmp_path / GUIDE).read_text(encoding="utf-8") == _template(GUIDE)


def test_windows_line_endings_do_not_count_as_an_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old_workspace(tmp_path, monkeypatch, **{GUIDE: "# шпаргалка 0.5.0\nрядок\n"})
    (tmp_path / GUIDE).write_bytes("# шпаргалка 0.5.0\r\nрядок\r\n".encode())
    done = refresh_workspace(tmp_path)
    assert done is not None and done.updated == [GUIDE] and done.moved == []


def test_next_release_uses_the_recorded_fingerprints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Після 0.6.0 папка пам'ятає, що ADN туди записав: список відбитків вручну вести не треба."""
    init_workspace(tmp_path)
    monkeypatch.setattr(workspace, "RELEASED_0_5_0", {})
    monkeypatch.setattr(workspace, "__version__", "9.0.0")
    new_text = _template(GUIDE) + "\nнове в 9.0.0\n"
    real = workspace._template_files

    def newer() -> list[tuple[str, str]]:
        return [(rel, new_text if rel == GUIDE else text) for rel, text in real()]

    monkeypatch.setattr(workspace, "_template_files", newer)
    done = refresh_workspace(tmp_path)
    assert done is not None and done.old == __version__ and done.updated == [GUIDE] and done.moved == []
    assert (tmp_path / GUIDE).read_text(encoding="utf-8") == new_text


def test_older_program_does_not_touch_a_newer_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Відкат на попередню версію: документи новішої версії не замінюються старими."""
    init_workspace(tmp_path)
    (tmp_path / GUIDE).write_text("# новіша шпаргалка\n", encoding="utf-8")
    monkeypatch.setattr(workspace, "__version__", "0.1.0")
    assert refresh_workspace(tmp_path) is None
    assert (tmp_path / GUIDE).read_text(encoding="utf-8") == "# новіша шпаргалка\n"


def test_adn_init_in_an_old_workspace_does_not_mark_it_up_to_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old_workspace(tmp_path, monkeypatch, **{GUIDE: "# шпаргалка 0.5.0\n"})
    init_workspace(tmp_path)  # «безпечно запускати повторно»
    assert not (tmp_path / STATE_FILE).exists()
    done = refresh_workspace(tmp_path)
    assert done is not None and done.updated == [GUIDE]


def test_adn_run_refreshes_an_old_workspace_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from adn import guided

    _old_workspace(tmp_path, monkeypatch, **{GUIDE: "# шпаргалка 0.5.0\n", EXAMPLE: "# приклад 0.5.0\n"})
    (tmp_path / EXAMPLE).write_text("# мій варіант\n", encoding="utf-8")
    guided._ensure_workspace(tmp_path)
    out = capsys.readouterr().out
    assert f"0.5.0 → {__version__}" in out and "Документація й приклади" in out
    assert "configs/pet-feed.config.yaml" in out
    assert (tmp_path / "configs" / "pet-feed.config.yaml").read_text(encoding="utf-8") == "# мій варіант\n"
    guided._ensure_workspace(tmp_path)
    assert "ADN оновлено" not in capsys.readouterr().out  # лише раз
