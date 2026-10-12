"""Три аркуші: result, unique, out_of_market. write_only, без стилів."""
from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from openpyxl import Workbook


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
    ws.append(result_headers)
    n = 0
    for row in result_rows:
        ws.append(list(row))
        n += 1
    u = wb.create_sheet("unique")
    u.append(unique_headers)
    for row in unique_rows:
        u.append(list(row))
    d = wb.create_sheet("out_of_market")
    d.append(dropped_headers)
    for row in dropped_rows:
        d.append(list(row))
    wb.save(path)
    return n
