"""Контекст CLI: .env, профіль, шляхи."""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

from normalizer.env import get, get_bool, load_env

ROOT = Path(__file__).resolve().parents[2]


def boot():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    load_env(str(ROOT / ".env"))


def default_project() -> str | None:
    return get("ADN_PROJECT") or get("NORMALIZER_PROJECT")


def use_cache() -> bool:
    return get_bool("ADN_USE_CACHE", get_bool("NORMALIZER_USE_CACHE", True))


def resolve_project(explicit: str | None) -> str:
    path = explicit or default_project()
    if not path:
        raise SystemExit("Не задано --project і немає ADN_PROJECT / NORMALIZER_PROJECT")
    p = Path(path)
    if not p.is_absolute():
        p = (ROOT / p).resolve()
    if not p.is_dir():
        raise SystemExit(f"Немає профілю: {p}")
    return str(p)


def looks_like_gold(path: str) -> bool:
    try:
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        gold = False
        for name in wb.sheetnames:
            hdr = [c.value for c in next(wb[name].iter_rows(max_row=1))]
            names = {str(h) for h in hdr if h}
            if {"Product name", "Subbrand", "KD"} <= names:
                gold = True
                break
        wb.close()
        return gold
    except Exception:
        return False


def xlsx_list(folder: Path) -> list[Path]:
    """xlsx у каталозі та підкаталогах, новіші спочатку."""
    if not folder.is_dir():
        return []
    files = [
        p for p in folder.rglob("*.xlsx")
        if not p.name.startswith("~$")
    ]
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def output_dir(project_path: str, *, create: bool = True) -> Path:
    folder = ROOT / "data" / "output" / Path(project_path).name
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    return folder


def default_output(project_path: str, input_path: str, *, kind: str = "run",
                   create: bool = True) -> Path:
    """Новий файл на кожен прогін: data/output/<проєкт>/<вхід>__<kind>_<дата-час>.xlsx

    Не пише в плоский data/output/ і не перезаписує normalized_2024-12.xlsx.
    Дата в імені — час прогону, не дата в назві сирого файла (та часто день вивантаження).
    """
    stem = Path(input_path).stem
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    return output_dir(project_path, create=create) / f"{stem}__{kind}_{stamp}.xlsx"


def resolve_write_path(path: Path, *, overwrite: bool) -> Path:
    """Якщо файл є і overwrite=False — сусіднє ім'я з часовою міткою."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if overwrite or not path.exists():
        return path
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    alt = path.with_name(f"{path.stem}__{stamp}{path.suffix}")
    n = 2
    while alt.exists():
        alt = path.with_name(f"{path.stem}__{stamp}_{n}{path.suffix}")
        n += 1
    return alt


def pick_output(explicit: Path | None, project_path: str, input_path: str, *,
                yes: bool, kind: str = "run") -> tuple[Path, Path | None]:
    """Повертає (шлях запису, шлях який відхилили бо вже існував)."""
    if explicit:
        dest = Path(explicit)
        if dest.exists() and not yes:
            suggested = default_output(project_path, input_path, kind=kind, create=False)
            raise SystemExit(
                f"Файл уже є: {dest}\n"
                f"Не перезаписую старий прогін (дата файла — попередній запуск).\n"
                f"Новий шлях: {suggested}\n"
                f"Або повторіть з --yes, щоб перезаписати."
            )
        dest.parent.mkdir(parents=True, exist_ok=True)
        return dest, None
    dest = default_output(project_path, input_path, kind=kind)
    actual = resolve_write_path(dest, overwrite=False)
    return actual, None
