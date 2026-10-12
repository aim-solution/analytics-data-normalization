"""Крок 7 — вивід: нормалізовані рядки, черга на перегляд, відсіяне, зведення."""
from collections import Counter, OrderedDict
from pathlib import Path

import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.workbook import Workbook

from adn import ctx

from .alias_draft import suggest_alias
from .textnorm import key_exact

HEAD = Font(bold=True, color="FFFFFF")
FILL = PatternFill("solid", fgColor="F46857")
WIDE = {"_item_text": 70, "_source_description": 110, "description": 110,
        "_flags": 34, "Product name": 26, "Subbrand": 24, "UA Company": 28,
        "Foreign partner": 26, "_fix_subbrand": 22, "_fix_alias": 20,
        "_occurrences": 12, "_cum_share": 12}

WRITE_ONLY_AFTER = 3_000
DROPPED_COLS = ["Код", "Причина", "Опис"]
HOWTO = [
    ("Цей файл", ""),  # підставляє _howto_rows
    ("preview", "Підсумок, топ Subbrand, топ невпізнаних, зразки. Аркуш у цьому файлі — відкривай його першим."),
    ("review_queue", "Формулювання, де система не впевнена. Одна дія на рядок."),
    ("_ok", "Усе вірно — це формулювання більше не питають."),
    ("_fix_subbrand", "Не той Subbrand. Виправляє лише цей текст."),
    ("_fix_subbrand + _fix_alias", "Є коротка ознака в тексті. Виправляє всі рядки з нею."),
    ("_suggest_alias", "Чернетка з тексту. Не пишеться в словник, поки не скопіюєш у _fix_alias."),
    ("dropped", "Відсіяне префільтром. Випадкові ~50: чи немає потрібного товару."),
    ("run_summary", "Лічильник того самого файла, не окремий результат. Рядок «Простими словами»."),
    ("Далі", ""),
]
WORK_REVIEW = [
    "_ok", "_fix_subbrand", "_fix_alias", "_suggest_alias", "_note",
    "_occurrences", "_cum_share", "_flags", "_confidence",
    "Subbrand", "Type", "Brand", "_item_text",
]


def collapse_review(review: list) -> list:
    """Один рядок на key_exact фрагмента, відсортовано за частотою (timsort).

    Аналітик працює з формулюваннями, не з 375 тис. копій. Застосування
    review apply не змінюється: лишаються _item_text і колонки дій.
    """
    groups = OrderedDict()
    for r in review:
        key = key_exact(r.get("_item_text") or "")
        if key not in groups:
            groups[key] = dict(r)
            groups[key]["_occurrences"] = 0
        groups[key]["_occurrences"] += 1
    rows = list(groups.values())
    rows.sort(key=lambda x: -x["_occurrences"])
    total = sum(x["_occurrences"] for x in rows) or 1
    run = 0
    for x in rows:
        run += x["_occurrences"]
        x["_cum_share"] = run / total
        if not str(x.get("Subbrand") or "").strip():
            x["_suggest_alias"] = suggest_alias(x.get("_item_text") or "")
    return rows


def _with_review_meta(review_cols, review):
    cols = list(review_cols)
    if not review or "_occurrences" not in review[0]:
        return cols
    extra = [c for c in ("_occurrences", "_cum_share") if c not in cols]
    if not extra:
        return cols
    if "_note" in cols:
        i = cols.index("_note") + 1
        return cols[:i] + extra + cols[i:]
    return extra + cols


def _sheet_regular(wb, title, columns, rows):
    ws = wb.create_sheet(title)
    ws.append(columns)
    for c in range(1, len(columns) + 1):
        ws.cell(row=1, column=c).font = HEAD
        ws.cell(row=1, column=c).fill = FILL
    n = 0
    for r in rows:
        ws.append([r.get(c) for c in columns])
        n += 1
    ws.freeze_panes = "A2"
    for i, c in enumerate(columns, start=1):
        ws.column_dimensions[get_column_letter(i)].width = WIDE.get(
            c, min(max(12, len(str(c)) + 2), 40))
    if n:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{n + 1}"
    return ws


def _howto_rows(omit_normalized):
    if not omit_normalized:
        return [
            ("Цей файл",
             "Фінальний файл. Аркуш normalized — один рядок = позиція. "
             "Спочатку відкрий аркуш preview у цьому файлі."),
            ("preview", HOWTO[1][1]),
            ("normalized", "Результат. Лише колонки профілю, без службових полів. Тут не розмічати."),
            ("dropped", "Відсіяне префільтром. Випадкові ~50: чи немає потрібного товару."),
            ("run_summary", "Лічильник того самого файла, не окремий результат."),
            ("Далі", "Ще цикл словника: adn apply --project … цей xlsx, потім adn run --project … --full"),
        ]
    head = ("Цей файл", "Робочий файл: зведення і черга. Усіх рядків тут немає.")
    extra = ("normalized", "Немає тут. Повний рядок-у-рядок: adn run --project … --full")
    tail = ("Далі", "adn apply --project … --workbook цей-файл   потім знову   adn run --project …")
    return [head] + HOWTO[1:-1] + [extra, tail]


def _sheet_howto(wb, omit_normalized=True):
    ws = wb.create_sheet("як_працювати", 0)
    ws.append(["Крок / аркуш", "Що робити"])
    ws.cell(row=1, column=1).font = HEAD
    ws.cell(row=1, column=1).fill = FILL
    ws.cell(row=1, column=2).font = HEAD
    ws.cell(row=1, column=2).fill = FILL
    for a, b in _howto_rows(omit_normalized):
        ws.append([a, b])
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 88
    ws.freeze_panes = "A2"
    return ws


def _sheet_stream(wb, title, columns, rows):
    """write_only: без стилю кожної клітинки (вузьке місце на 500к рядках)."""
    ws = wb.create_sheet(title)
    ws.append(columns)
    for r in rows:
        ws.append([r.get(c) for c in columns])
    return ws


def build_preview(normalized: list, review: list, limit: int = 30) -> dict:
    """Те, що можна відкрити й прочитати: топ Subbrand, хвіст, зразки."""
    sb = Counter()
    samples = []
    for r in normalized:
        name = str(r.get("Subbrand") or "").strip()
        if not name:
            continue
        sb[name] += 1
        if len(samples) < 20:
            samples.append(r)
    unmatched = [r for r in review if not str(r.get("Subbrand") or "").strip()]
    return {
        "top_subbrands": sb.most_common(limit),
        "n_subbrands": len(sb),
        "n_resolved": sum(sb.values()),
        "unmatched": unmatched[:limit],
        "samples": samples,
    }


def _fill_preview(ws, summary, preview):
    ws.append(["Показник", "Значення", "", ""])
    for k, v in summary.items():
        if str(k).startswith("_"):
            continue
        ws.append([k, v, "", ""])
    ws.append([])
    ws.append(["Subbrand (топ)", "Рядків", "", ""])
    for name, n in preview.get("top_subbrands") or []:
        ws.append([name, n, "", ""])
    ws.append([])
    ws.append(["Входжень", "Невпізнаний фрагмент", "", ""])
    for r in preview.get("unmatched") or []:
        ws.append([r.get("_occurrences"), (r.get("_item_text") or "")[:240], "", ""])
    ws.append([])
    ws.append(["Зразок Subbrand", "Brand", "Type", "Фрагмент"])
    for r in preview.get("samples") or []:
        ws.append([
            r.get("Subbrand"), r.get("Brand"), r.get("Type"),
            (r.get("_item_text") or "")[:240],
        ])


def write_preview_sidecar(output_path: str, summary: dict, preview: dict) -> Path:
    path = ctx.preview_sidecar_path(output_path)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "preview"
    _fill_preview(ws, summary, preview)
    ws.column_dimensions["A"].width = 44
    ws.column_dimensions["B"].width = 22
    ws.column_dimensions["C"].width = 16
    ws.column_dimensions["D"].width = 80
    wb.save(path)
    return path


def write_latest_pointer(output_path: str, summary: dict, preview_path: str | None = None,
                         *, delivery: bool = False) -> str:
    dest = Path(output_path)
    pointer = ctx.latest_pointer_path(dest)
    lines = [
        dest.name,
        str(dest.resolve()),
        f"словник і правила: {summary.get('Закрито словником і правилами', '')}",
        f"черга (позиції): {summary.get('У черзі на перегляд', '')}",
        f"черга (формулювання): {summary.get('Унікальних формулювань у черзі', '')}",
        f"Subbrand: {summary.get('Унікальних Subbrand', '')}",
    ]
    if preview_path:
        lines.append(str(Path(preview_path).resolve()))
    text = "\n".join(lines) + "\n"
    pointer.write_text(text, encoding="utf-8")
    if delivery:
        ctx.final_pointer_path(dest).write_text(text, encoding="utf-8")
    return text


def _dropped_row(d):
    return {
        "Код": d.get("hs_code"),
        "Причина": d.get("_drop_reason"),
        "Опис": str(d.get("description") or "")[:500],
    }


def _iter_dropped(dropped):
    for d in dropped:
        yield _dropped_row(d)


def write(path, schema, normalized, review, dropped, summary, omit_normalized=False,
          preview=None, carry_columns=None):
    face = list(schema["columns"])
    for name in carry_columns or []:
        if name not in face:
            face.append(name)
    cols = face + list(schema["audit_columns"])
    full_review = _with_review_meta(schema.get("review_columns") or cols, review)
    extra_ok = ("_occurrences", "_cum_share", "_suggest_alias")
    missing = [c for c in full_review if c not in cols and c not in extra_ok]
    if missing:
        raise ValueError(f"review_columns посилається на неіснуючі колонки: {missing}")
    if omit_normalized:
        review_cols = [c for c in WORK_REVIEW if c in full_review or c in extra_ok]
        if "_item_text" not in review_cols:
            review_cols.append("_item_text")
    else:
        review_cols = full_review
    public = {k: v for k, v in summary.items() if not str(k).startswith("_")}

    large = (not omit_normalized) and len(normalized) >= WRITE_ONLY_AFTER
    if large:
        wb = Workbook(write_only=True)
        ws = wb.create_sheet("як_працювати")
        ws.append(["Крок / аркуш", "Що робити"])
        for a, b in _howto_rows(False):
            ws.append([a, b])
        if preview:
            ws = wb.create_sheet("preview")
            _fill_preview(ws, public, preview)
        _sheet_stream(wb, "normalized", face, normalized)
        _sheet_stream(wb, "dropped", DROPPED_COLS, _iter_dropped(dropped))
        ws = wb.create_sheet("run_summary")
        ws.append(["Показник", "Значення"])
        for k, v in public.items():
            ws.append([k, v])
        wb.save(path)
        return

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    _sheet_howto(wb, omit_normalized=omit_normalized)
    if preview:
        ws = wb.create_sheet("preview")
        _fill_preview(ws, public, preview)
        ws.column_dimensions["A"].width = 44
        ws.column_dimensions["B"].width = 22
        ws.column_dimensions["C"].width = 16
        ws.column_dimensions["D"].width = 80
    if not omit_normalized:
        _sheet_regular(wb, "normalized", face, normalized)
        _sheet_regular(wb, "dropped", DROPPED_COLS, _iter_dropped(dropped))
    else:
        _sheet_regular(wb, "review_queue", review_cols, review)
        _sheet_regular(wb, "dropped", DROPPED_COLS, _iter_dropped(dropped))
    ws = wb.create_sheet("run_summary")
    ws.append(["Показник", "Значення"])
    ws.cell(row=1, column=1).font = HEAD
    ws.cell(row=1, column=1).fill = FILL
    ws.cell(row=1, column=2).font = HEAD
    ws.cell(row=1, column=2).fill = FILL
    for k, v in public.items():
        ws.append([k, v])
    ws.column_dimensions["A"].width = 46
    ws.column_dimensions["B"].width = 18
    wb.save(path)
