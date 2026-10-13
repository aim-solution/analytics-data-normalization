"""Три аркуші: result, unique, out_of_market. write_only.

Шапка колонок fields (розібрані з опису) — бренд #f46857, білий текст.
"""
from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font, PatternFill

BRAND_FILL = PatternFill("solid", fgColor="F46857")
BRAND_FONT = Font(bold=True, color="FFFFFF")


def field_header_indexes(headers: list[str], kind: str) -> set[int]:
    """Індекси шапок fields. result: після «Опис» до «_check». unique: після «Представник»."""
    if kind == "result":
        if "Опис" not in headers or "_check" not in headers:
            return set()
        start = headers.index("Опис") + 1
        end = headers.index("_check")
        return set(range(start, end))
    if kind == "unique":
        if "Представник" not in headers:
            return set()
        start = headers.index("Представник") + 1
        end = len(headers)
        for i in range(start, len(headers)):
            name = headers[i]
            if isinstance(name, str) and (name.startswith("_src:") or name in {"_check", "_cluster"}):
                end = i
                break
        return set(range(start, end))
    return set()


def append_header(ws, headers: list[str], kind: str) -> None:
    highlight = field_header_indexes(headers, kind)
    cells = []
    for i, name in enumerate(headers):
        cell = WriteOnlyCell(ws, value=name)
        if i in highlight:
            cell.font = BRAND_FONT
            cell.fill = BRAND_FILL
        cells.append(cell)
    ws.append(cells)


def write_workbook(
    path: str | Path,
    *,
    result_headers: list[str],
    result_rows: Iterable,
    unique_headers: list[str],
    unique_rows: list,
    dropped_headers: list[str],
    dropped_rows: list,
) -> int:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("result")
    append_header(ws, result_headers, "result")
    n = 0
    for row in result_rows:
        ws.append(list(row))
        n += 1
    u = wb.create_sheet("unique")
    append_header(u, unique_headers, "unique")
    for row in unique_rows:
        u.append(list(row))
    d = wb.create_sheet("out_of_market")
    d.append(dropped_headers)
    for row in dropped_rows:
        d.append(list(row))
    wb.save(path)
    return n
