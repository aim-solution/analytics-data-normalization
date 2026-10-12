"""Ініціалізація і перевірка профілю ринку."""
from __future__ import annotations

import re
import shutil
from pathlib import Path

import yaml

from adn.ctx import ROOT

TEMPLATE = ROOT / "projects" / "_template"
CANON = [
    "company", "company_code", "partner", "date", "month", "year",
    "direction", "hs_code", "hs_group", "hs_name", "description",
    "origin_country", "partner_country", "qty1", "value_usd",
]


def init_project(project_id: str, title: str, *,
                 source_xlsx: str | None = None,
                 columns: dict | None = None,
                 sheet=0,
                 hs_codes: list[str] | None = None,
                 keywords: list[str] | None = None) -> Path:
    dest = ROOT / "projects" / project_id
    if dest.exists():
        raise SystemExit(f"Профіль уже є: projects/{project_id}")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", project_id):
        raise SystemExit("id профілю: лише [a-z0-9-], починається з літери/цифри")
    shutil.copytree(TEMPLATE, dest)
    keep = dest / "dict" / ".keep"
    if keep.exists():
        keep.unlink()
    (dest / "var").mkdir(exist_ok=True)
    var_keep = dest / "var" / ".keep"
    if var_keep.exists():
        var_keep.unlink()
    from datetime import date
    meta = {
        "id": project_id,
        "title": title or project_id,
        "schema_version": 2,
        "created_at": date.today().isoformat(),
        "created_by": "adn project init",
    }
    (dest / "project.yaml").write_text(
        yaml.safe_dump(meta, allow_unicode=True, sort_keys=False), encoding="utf-8")
    src = yaml.safe_load((dest / "source.yaml").read_text(encoding="utf-8"))
    if columns:
        merged = {**(src.get("columns") or {}), **columns}
        src["columns"] = {k: v for k, v in merged.items() if v and str(v) != "CHANGE_ME"}
    src["sheet"] = sheet
    (dest / "source.yaml").write_text(
        yaml.safe_dump(src, allow_unicode=True, sort_keys=False), encoding="utf-8")
    flt = yaml.safe_load((dest / "filters.yaml").read_text(encoding="utf-8")) or {}
    if hs_codes:
        flt["hs_whitelist"] = [str(x) for x in hs_codes if x]
    if keywords:
        flt["require_any"] = [str(x) for x in keywords if x]
    (dest / "filters.yaml").write_text(
        yaml.safe_dump(flt, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return dest


def peek_xlsx_headers(path: str, sheet=0) -> tuple[list[str], list[str]]:
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    names = list(wb.sheetnames)
    ws = wb.worksheets[sheet] if isinstance(sheet, int) else wb[sheet]
    hdr = [c.value for c in next(ws.iter_rows(max_row=1))]
    wb.close()
    return names, [str(h) for h in hdr if h]


def describe_input(project_path: str, input_path: str) -> dict:
    """Аркуш, шапка і два приклади опису — щоб не відкривати 500к рядків."""
    from normalizer.config import Project
    import openpyxl
    p = Project(project_path)
    sheet = (p.source or {}).get("sheet", 0)
    desc_col = ((p.source or {}).get("columns") or {}).get("description")
    wb = openpyxl.load_workbook(input_path, read_only=True, data_only=True)
    names = list(wb.sheetnames)
    ws = wb.worksheets[sheet] if isinstance(sheet, int) else wb[sheet]
    it = ws.iter_rows(values_only=True)
    hdr = list(next(it))
    pos = {h: i for i, h in enumerate(hdr) if h is not None}
    samples = []
    if desc_col and desc_col in pos:
        for r in it:
            text = str(r[pos[desc_col]] or "").strip()
            if text:
                samples.append(text[:180])
            if len(samples) >= 2:
                break
    wb.close()
    return {
        "sheet": ws.title,
        "sheets": names,
        "n_columns": len(pos),
        "description_col": desc_col,
        "samples": samples,
    }


def check_project(project_path: str, input_path: str | None = None) -> list[str]:
    from normalizer.config import Project
    errors = []
    try:
        p = Project(project_path)
    except Exception as e:
        return [f"не вдалося завантажити профіль: {e}"]
    mapping = (p.source or {}).get("columns") or {}
    missing_map = [k for k in ("description", "hs_code") if k not in mapping]
    if missing_map:
        errors.append(f"source.yaml: немає канонічних полів {missing_map}")
    placeholders = [k for k, v in mapping.items() if str(v) == "CHANGE_ME"]
    if placeholders:
        errors.append(f"source.yaml: не заповнено колонки {placeholders}")
    for name, patterns in (("require_any", p.filters.get("require_any") or []),
                           ("exclude_any", p.filters.get("exclude_any") or [])):
        for pat in patterns:
            try:
                re.compile(pat, re.I)
            except re.error as e:
                errors.append(f"filters.yaml {name}: {pat!r} — {e}")
    for key, val in (p.parse or {}).items():
        if not val or key in ("mode",):
            continue
        try:
            re.compile(str(val), re.I)
        except re.error as e:
            errors.append(f"parse.yaml {key}: {e}")
    if input_path:
        try:
            names, hdr = peek_xlsx_headers(input_path, p.source.get("sheet", 0))
        except Exception as e:
            errors.append(f"не прочитати файл: {e}")
            return errors
        have = set(hdr)
        from normalizer.ingest import carry_columns
        wanted = [v for v in mapping.values() if v and v != "CHANGE_ME"]
        wanted += carry_columns(p.source)
        miss = [v for v in wanted if v not in have]
        if miss:
            errors.append(f"у файлі немає колонок {miss}. Є: {sorted(have)[:20]}")
        if not names:
            errors.append("у файлі немає аркушів")
    return errors
