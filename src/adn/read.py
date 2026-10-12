"""Читання xlsx: лише колонка опису, УКТЗЕД і keep. Calamine, запас — openpyxl."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adn.market import Market, MarketError


def _cell(row: list, idx: int | None):
    if idx is None or idx < 0 or idx >= len(row):
        return None
    return row[idx]


def _sheet_rows(path: Path, sheet) -> tuple[str, list[list]]:
    try:
        from python_calamine import CalamineWorkbook
        wb = CalamineWorkbook.from_path(str(path))
        names = list(wb.sheet_names)
        if isinstance(sheet, int):
            if sheet < 0 or sheet >= len(names):
                raise MarketError(f"аркуш {sheet} не існує, є: {names}")
            name = names[sheet]
        else:
            name = str(sheet)
            if name not in names:
                raise MarketError(f"немає аркуша {name!r}, є: {names}")
        data = wb.get_sheet_by_name(name).to_python(skip_empty_area=False)
        return name, data
    except ImportError:
        pass
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        if isinstance(sheet, int):
            ws = wb.worksheets[sheet]
        else:
            if str(sheet) not in wb.sheetnames:
                raise MarketError(f"немає аркуша {sheet!r}, є: {wb.sheetnames}")
            ws = wb[str(sheet)]
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        return ws.title, rows
    finally:
        wb.close()


def _index_headers(headers: list) -> dict[Any, int]:
    return {h: i for i, h in enumerate(headers) if h is not None and str(h).strip() != ""}


@dataclass
class Row:
    n: int
    description: str
    hs_code: Any
    keep: dict[str, Any]


def needed_columns(market: Market) -> list[str]:
    cols = [market.description, *market.keep]
    if market.hs_code:
        cols.append(market.hs_code)
    seen, out = set(), []
    for c in cols:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def iter_rows(path: str | Path, market: Market) -> Iterator[Row]:
    path = Path(path)
    _name, data = _sheet_rows(path, market.sheet)
    if not data:
        return
    headers = list(data[0])
    pos = _index_headers(headers)
    missing = [c for c in needed_columns(market) if c not in pos]
    if missing:
        raise MarketError(
            f"у файлі немає колонок: {missing}. Доступні: {list(pos)}"
        )
    di = pos[market.description]
    hi = pos.get(market.hs_code) if market.hs_code else None
    keep_i = [(c, pos[c]) for c in market.keep]
    for n, raw in enumerate(data[1:], start=2):
        if raw is None:
            continue
        row = list(raw) if not isinstance(raw, list) else raw
        desc = _cell(row, di)
        if desc is None or str(desc).strip() == "":
            continue
        yield Row(
            n=n,
            description=str(desc),
            hs_code=_cell(row, hi) if hi is not None else None,
            keep={c: _cell(row, i) for c, i in keep_i},
        )


def peek_headers(path: str | Path, sheet=0, sample_rows: int = 40) -> tuple[Any, list, list[list]]:
    """(назва аркуша, заголовки, кілька рядків) — для чернетки ринку."""
    name, data = _sheet_rows(Path(path), sheet)
    if not data:
        return name, [], []
    headers = list(data[0])
    sample = [list(r) for r in data[1:sample_rows + 1]]
    return name, headers, sample


def guess_description(headers: list, sample: list[list]) -> str | None:
    named = []
    for h in headers:
        s = str(h or "").lower()
        if any(w in s for w in ("номенклатур", "опис", "ccd_sd", "description", "name_prim")):
            named.append(h)
    if named:
        return named[0]
    best, best_score = None, -1
    for i, h in enumerate(headers):
        if h is None:
            continue
        lens = []
        for r in sample:
            if i < len(r) and isinstance(r[i], str):
                lens.append(len(r[i]))
        score = sum(lens) / max(len(lens), 1)
        if score > best_score:
            best, best_score = h, score
    return best


def guess_hs(headers: list) -> str | None:
    for h in headers:
        s = str(h or "").lower()
        if "уктзед" in s or s in {"tv", "hs", "hs code", "hs_code"}:
            return h
    return None
