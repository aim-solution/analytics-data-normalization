"""Крок 7 — вивід: нормалізовані рядки, черга на перегляд, відсіяне, зведення."""
import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HEAD = Font(bold=True, color="FFFFFF")
FILL = PatternFill("solid", fgColor="F46857")
TOP = Alignment(vertical="top", wrap_text=False)

# Текстові колонки, які треба читати очима, а не мружитись
WIDE = {"_item_text": 70, "_source_description": 110, "description": 110,
        "_flags": 34, "Product name": 26, "Subbrand": 24, "UA Company": 28,
        "Foreign partner": 26, "_fix_subbrand": 22, "_fix_alias": 20}


def _sheet(wb, title, columns, rows):
    ws = wb.create_sheet(title)
    ws.append(columns)
    for c in range(1, len(columns) + 1):
        ws.cell(row=1, column=c).font = HEAD
        ws.cell(row=1, column=c).fill = FILL
    for r in rows:
        ws.append([r.get(c) for c in columns])
    ws.freeze_panes = "A2"
    for i, c in enumerate(columns, start=1):
        ws.column_dimensions[get_column_letter(i)].width = WIDE.get(c, min(max(12, len(str(c)) + 2), 40))
        if c in ("_item_text", "_source_description", "description"):
            for r in range(2, len(rows) + 2):
                ws.cell(row=r, column=i).alignment = TOP
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{len(rows) + 1}"
    return ws


def write(path, schema, normalized, review, dropped, summary):
    cols = schema["columns"] + schema["audit_columns"]
    review_cols = schema.get("review_columns") or cols
    missing = [c for c in review_cols if c not in cols]
    if missing:
        raise ValueError(f"review_columns посилається на неіснуючі колонки: {missing}")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    _sheet(wb, "normalized", cols, normalized)
    _sheet(wb, "review_queue", review_cols, review)
    _sheet(wb, "dropped", ["_row_uid", "hs_code", "company", "_drop_reason", "description"],
           [{"_row_uid": d.get("_row_uid"), "hs_code": d.get("hs_code"),
             "company": d.get("company"), "_drop_reason": d.get("_drop_reason"),
             "description": str(d.get("description") or "")[:32000]} for d in dropped])
    ws = wb.create_sheet("run_summary")
    ws.append(["Показник", "Значення"])
    ws.cell(row=1, column=1).font = HEAD; ws.cell(row=1, column=1).fill = FILL
    ws.cell(row=1, column=2).font = HEAD; ws.cell(row=1, column=2).fill = FILL
    for k, v in summary.items():
        ws.append([k, v])
    ws.column_dimensions["A"].width = 46
    ws.column_dimensions["B"].width = 18
    wb.save(path)
