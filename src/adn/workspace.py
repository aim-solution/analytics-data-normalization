"""`adn init`: робоча папка (configs/, data/input, data/output, .env) без ручного створення."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import resources
from pathlib import Path

DIRS = ("configs", "data/input", "data/output")
EXAMPLES_DIR = "configs/examples"


@dataclass(frozen=True)
class Item:
    path: Path
    created: bool  # False — вже існував і не змінений


def _template(*parts: str):
    node = resources.files("adn") / "templates"
    for part in parts:
        node = node / part
    return node


def init_workspace(root: Path) -> list[Item]:
    """Створює відсутнє, наявне не чіпає (ні .env, ні конфіги) — безпечно запускати повторно."""
    items: list[Item] = []

    def ensure_dir(rel: str) -> None:
        path = root / rel
        existed = path.is_dir()
        path.mkdir(parents=True, exist_ok=True)
        items.append(Item(path, not existed))

    def ensure_file(rel: str, text: str) -> None:
        path = root / rel
        if path.exists():
            items.append(Item(path, False))
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        items.append(Item(path, True))

    for rel in DIRS:
        ensure_dir(rel)
    ensure_file(".env", _template("env.example").read_text(encoding="utf-8"))
    ensure_dir(EXAMPLES_DIR)
    for example in sorted(_template("configs").iterdir(), key=lambda p: p.name):
        if example.name.endswith(".yaml"):
            ensure_file(f"{EXAMPLES_DIR}/{example.name}", example.read_text(encoding="utf-8"))
    return items
