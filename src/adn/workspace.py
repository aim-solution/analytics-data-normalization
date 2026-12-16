"""`adn init`: робоча папка (configs/, data/input, data/output, docs/, .env) без ручного створення."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

DIRS = ("configs", "data/input", "data/output")
ENV_FILE = ".env"


@dataclass(frozen=True)
class Item:
    path: Path
    created: bool  # False — вже існував і не змінений


def _templates() -> Traversable:
    return resources.files("adn") / "templates"


def _walk(node: Traversable, prefix: str = "") -> list[tuple[str, Traversable]]:
    """Усі файли шаблонів під node: (відносний шлях з '/', вміст)."""
    found: list[tuple[str, Traversable]] = []
    for child in sorted(node.iterdir(), key=lambda p: p.name):
        rel = f"{prefix}{child.name}"
        if child.is_dir():
            if child.name != "__pycache__":
                found.extend(_walk(child, f"{rel}/"))
        else:
            found.append((rel, child))
    return found


def init_workspace(root: Path, *, full: bool = True) -> list[Item]:
    """Створює відсутнє, наявне не чіпає (ні .env, ні ваші конфіги) — безпечно запускати повторно.

    `full=False` — лише папки й .env (без прикладів і документації, які користувач міг видалити).
    """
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
    ensure_file(ENV_FILE, (_templates() / "env.example").read_text(encoding="utf-8"))
    if not full:
        return items
    for rel, node in _walk(_templates() / "configs", "configs/"):
        ensure_file(rel, node.read_text(encoding="utf-8"))
    for rel, node in _walk(_templates() / "docs", "docs/"):
        ensure_file(rel, node.read_text(encoding="utf-8"))
    return items


def is_workspace(root: Path) -> bool:
    """Папка вже підготовлена (є .env і data/)."""
    return (root / ENV_FILE).is_file() and (root / "data").is_dir()
