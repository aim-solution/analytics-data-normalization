"""Контекст CLI: .env, профіль, шляхи."""
from __future__ import annotations

import sys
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
    if not folder.is_dir():
        return []
    return sorted(
        p for p in folder.glob("*.xlsx")
        if not p.name.startswith("~$")
    )


def default_output(project_path: str, input_path: str) -> Path:
    name = Path(project_path).name
    stem = Path(input_path).stem
    out = ROOT / "data" / "output"
    out.mkdir(parents=True, exist_ok=True)
    return out / f"{name}_{stem}.xlsx"
