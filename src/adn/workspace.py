"""`adn init`: робоча папка (configs/, data/input, data/output, docs/, .env) без ручного створення."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

import yaml

from adn import __version__

DIRS = ("configs", "data/input", "data/output")
ENV_FILE = ".env"
# Версія ADN, що востаннє оновлювала папку, і відбитки файлів, які вона записала в docs/ та
# configs/examples/: файл із таким відбитком аналітик не змінював, його можна замінити новим.
STATE_FILE = ".adn-workspace.yml"
OWNED = ("configs", "docs")  # теки шаблонів, які ADN оновлює сам (у configs/ — лише examples/)
# 0.5.0 ще не записувала STATE_FILE: відбитки її файлів (текст із \n, UTF-8, sha256) — з релізу
# на GitHub і з попередніх збірок 0.5.0, які могли потрапити до аналітиків (інша шпаргалка).
RELEASED_0_5_0: dict[str, tuple[str, ...]] = {
    "configs/examples/customs/advertising-sheets.config.yaml": (
        "8f10fc3b111c8ce74598bbd11593cd69437f40224328a4360df16506f252b295",
    ),
    "configs/examples/customs/thermal-insulation.config.yaml": (
        "0bed2cb1e3e58891bb11133bc2eddbdd3ecd4febcbbed1fa9b215dc81dc05925",
    ),
    "configs/examples/generic-annotated.config.yaml": (
        "b473fca8e493c95ff07fc079153feae6849a258f87b166f4880ad2d73215cebb",
    ),
    "configs/examples/pdv/bent-steel-profile.config.yaml": (
        "1d66eaa910d88d599469745014ff112d7def427210f64a9ea95dcb034fac3cdc",
    ),
    "configs/examples/pdv/pet-feed.config.yaml": (
        "7dc529dee78e54e1ad2b4caf65db3f5743ee9a61420fb50eb332cd26692e53e3",
    ),
    "docs/cheatsheet.md": (
        "23d96e8ff4d1f24cc71a11bd11c6b5b1bb2de0e29bc3b9f34653b77714f5eb04",
        "cef93b0347fb5e9c0035f80393235ea962a06dd84e5d63d424a5e1ce1dca2717",
    ),
    "docs/config-guide.md": (
        "53467cd9cded5c50cbc58f0695fb248db495f5eedc3da93a0034e6d0bcb5c754",
    ),
}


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
    owned = _template_files()
    fresh = True
    for rel, text in owned:
        ensure_file(rel, text)
        fresh = fresh and items[-1].created
    # Стан — лише для щойно створених файлів ADN. У папці попередньої версії `adn init` нічого не
    # оновлює: інакше він позначив би старі документи новою версією, і оновлення їх уже не замінило б.
    if fresh and not (root / STATE_FILE).exists():
        _write_state(root, {rel: _sha(text) for rel, text in owned})
    return items


def _template_files() -> list[tuple[str, str]]:
    """Файли, які ADN кладе й оновлює в робочій папці: (шлях відносно папки, текст)."""
    return [
        (rel, node.read_text(encoding="utf-8"))
        for top in OWNED
        for rel, node in _walk(_templates() / top, f"{top}/")
    ]


@dataclass(frozen=True)
class Refresh:
    """Що змінило оновлення папки новою версією ADN."""

    old: str | None  # версія, що оновлювала папку раніше (None — 0.5.0, вона версії не записувала)
    new: str
    updated: list[str] = field(default_factory=list)  # замінено новою версією
    created: list[str] = field(default_factory=list)  # не було — додано
    moved: list[tuple[str, str]] = field(default_factory=list)  # змінене аналітиком → куди відкладено


def refresh_workspace(root: Path) -> Refresh | None:
    """Нова версія ADN оновлює свої файли в папці (docs/, configs/examples/); інше не чіпає.

    Файл, який аналітик змінив, не губиться: приклад конфігу стає власним конфігом у configs/
    (його можна обрати в adn run), документ — копією поруч (`*.edited.md`). None — оновлювати
    нічого: папка цієї версії або новішої (відкат на старішу програму не повертає старі документи)."""
    state = _read_state(root)
    old = state.get("version")
    if old is not None and _version(str(old)) >= _version(__version__):
        return None
    known = state.get("files") if old is not None else RELEASED_0_5_0
    known = known if isinstance(known, dict) else {}
    done = Refresh(old=str(old) if old is not None else None, new=__version__)
    written: dict[str, str] = {}
    for rel, text in _template_files():
        path = root / rel
        written[rel] = _sha(text)
        if not path.is_file():
            done.created.append(rel)
        else:
            current = _read_text(path)
            if current == text:
                continue
            if _sha(current) in _as_tuple(known.get(rel)):
                done.updated.append(rel)
            else:
                aside = _aside(root, rel)
                path.rename(root / aside)
                done.moved.append((rel, aside))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    _write_state(root, written)
    return done


def _aside(root: Path, rel: str) -> str:
    """Куди відкласти змінений аналітиком файл ADN, нічого не перезаписавши.

    Приклад конфігу → власний конфіг: configs/<назва>, а якщо зайнято — з джерелом у назві
    (configs/pet-feed.pdv.config.yaml); документ → поруч, docs/<назва>.edited.md."""
    parts = rel.split("/")
    if parts[0] == "configs":
        stem = parts[-1].removesuffix(".config.yaml")
        source = parts[-2] if len(parts) > 3 else "edited"  # configs/examples/<джерело>/<файл>
        names = [f"configs/{stem}", f"configs/{stem}.{source}"]
        suffix = ".config.yaml"
    else:
        stem, _, ext = rel.rpartition(".")
        names, suffix = [f"{stem}.edited"], f".{ext}"
    names += [f"{names[-1]}-{number}" for number in range(2, 100)]
    free = (f"{name}{suffix}" for name in names if not (root / f"{name}{suffix}").exists())
    return next(free, f"{names[-1]}{suffix}")


def _read_state(root: Path) -> dict[str, object]:
    path = root / STATE_FILE
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, yaml.YAMLError):
        data = None  # пошкоджений файл стану — як папка 0.5.0: змінене не перезапишеться
    return data if isinstance(data, dict) else {}


def _write_state(root: Path, files: dict[str, str]) -> None:
    text = (
        "# Службовий файл ADN: версія, що оновлювала цю папку, і відбитки її файлів у docs/ та\n"
        "# configs/examples/. Не редагуйте.\n"
        + yaml.safe_dump({"version": __version__, "files": files}, allow_unicode=True, sort_keys=True)
    )
    (root / STATE_FILE).write_text(text, encoding="utf-8", newline="\n")


def _read_text(path: Path) -> str:
    """Текст файлу з \n: Windows-редактор, що зберіг \r\n, — не правка аналітика."""
    return path.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")


def _as_tuple(value: object) -> tuple[object, ...]:
    return tuple(value) if isinstance(value, list | tuple) else (value,)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text)[:3])


def is_workspace(root: Path) -> bool:
    """Папка вже підготовлена (є .env і data/)."""
    return (root / ENV_FILE).is_file() and (root / "data").is_dir()
