"""Розклад розбіжностей маси і призначення. Числа для звіту, не для профілю."""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parents[2]
GOLD = ROOT / "data/input/Триплекс_1.xlsx"
MANUAL = (
    ROOT
    / "data/output/triplex-feed-manual-2026-10-02"
    / "Триплекс_1__run_2026-10-02_1647.xlsx"
)
TOL = Decimal("0.001")
CODE_AFTER_KG = re.compile(r"(?:кг|kg)\s*\.\s*\d", re.I)
PACKET = re.compile(r"пакет", re.I)
KET = re.compile(r"кет")


def dec(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value))
    text = str(value).replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def money(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01")))


def load_manual():
    wb = openpyxl.load_workbook(MANUAL, read_only=True, data_only=True)
    ws = wb["normalized"]
    rows = ws.iter_rows(values_only=True)
    header = [str(h) if h is not None else "" for h in next(rows)]
    idx = {name: i for i, name in enumerate(header)}
    out = {}
    for record in rows:
        if record is None or all(c is None for c in record):
            continue
        row_no = int(record[idx["Рядок"]])
        out[row_no] = {
            "brand": "" if record[idx["ТМ"]] is None else str(record[idx["ТМ"]]).strip(),
            "text": "" if record[idx["Номенклатура"]] is None else str(record[idx["Номенклатура"]]),
            "piece": dec(record[idx["Вага за штуку, кг"]]),
            "kg": dec(record[idx["Вага, кг"]]),
            "t": dec(record[idx["Вага, тонн"]]),
            "qty": dec(record[idx["Кількість"]]),
            "base": dec(record[idx["Обсяги постачання (база оподаткування) без урахування податку на додану вартість"]]) or Decimal(0),
            "appointment": "" if record[idx["Appointment"]] is None else str(record[idx["Appointment"]]).strip(),
            "feed": "" if record[idx["Type of feed"]] is None else str(record[idx["Type of feed"]]).strip(),
            "month": record[idx["Місяць"]],
        }
    wb.close()
    return out


def main():
    manual = load_manual()
    wb = openpyxl.load_workbook(GOLD, read_only=True, data_only=True)
    ws = wb["20244069_ПЗ_1"]
    rows = ws.iter_rows(values_only=True)
    header = list(next(rows))
    pos = {name: i for i, name in enumerate(header) if name is not None}
    by_brand_base = defaultdict(lambda: Decimal(0))
    by_brand_t = defaultdict(lambda: Decimal(0))
    by_brand_rows = Counter()
    by_month_base = defaultdict(lambda: Decimal(0))
    gap_brand = Counter()
    gap_kind = Counter()
    gap_delta = defaultdict(lambda: Decimal(0))
    largest = []
    appt_total = 0
    appt_packet = 0
    appt_ket = 0
    appt_examples = []
    extras = []

    for excel_row, record in enumerate(rows, start=2):
        item = manual.get(excel_row)
        if item is None:
            continue
        label = "" if record[pos["Type"]] is None else str(record[pos["Type"]]).strip()
        if label != "Корм для тварин":
            extras.append({
                "row": excel_row,
                "type": label,
                "brand": item["brand"],
                "base": money(item["base"]),
                "snippet": item["text"][:100],
            })
            continue
        by_brand_base[item["brand"]] += item["base"]
        by_brand_t[item["brand"]] += item["t"] or Decimal(0)
        by_brand_rows[item["brand"]] += 1
        by_month_base[int(item["month"])] += item["base"]
        text = item["text"]
        gold_appt = "" if record[pos["Appointment"]] is None else str(record[pos["Appointment"]]).strip()
        if gold_appt == "Собаки" and item["appointment"] == "Коти":
            appt_total += 1
            if PACKET.search(text):
                appt_packet += 1
            if KET.search(text):
                appt_ket += 1
            if len(appt_examples) < 4:
                appt_examples.append({"row": excel_row, "snippet": text[:110]})
        gold_kg = dec(record[pos["Вага, кг"]])
        if gold_kg is None or item["kg"] is None:
            continue
        delta = item["kg"] - gold_kg
        if abs(delta) <= TOL:
            continue
        gap_brand[item["brand"]] += 1
        if CODE_AFTER_KG.search(text) and item["piece"] is not None and item["piece"] >= 100:
            kind = "код після «кг.»"
        elif item["piece"] and dec(record[pos["Вага за штуку, кг"]]) and item["piece"] == Decimal("20") and dec(record[pos["Вага за штуку, кг"]]) == Decimal("12"):
            kind = "опис 20 кг, еталон 12 кг"
        else:
            kind = "інше"
        gap_kind[kind] += 1
        gap_delta[kind] += delta
        largest.append((abs(delta), excel_row, item["brand"], str(delta), item["piece"], gold_kg, text[:110]))

    wb.close()
    largest.sort(reverse=True)
    payload = {
        "by_brand": [
            {
                "brand": brand,
                "rows": by_brand_rows[brand],
                "base": money(by_brand_base[brand]),
                "tonnes": str((by_brand_t[brand]).quantize(Decimal("0.00001"))),
            }
            for brand, _n in by_brand_rows.most_common()
        ],
        "by_month_base_positive_kept": {str(m): money(v) for m, v in sorted(by_month_base.items())},
        "gap_brand": gap_brand.most_common(),
        "gap_kind": {k: {"rows": gap_kind[k], "delta_kg": str(gap_delta[k])} for k in gap_kind},
        "largest": [
            {
                "abs_kg": str(a),
                "row": row,
                "brand": brand,
                "delta_kg": delta,
                "cli_piece": str(piece),
                "gold_kg": str(gold),
                "snippet": snippet,
            }
            for a, row, brand, delta, piece, gold, snippet in largest[:8]
        ],
        "appointment_dogs_as_cats": {
            "rows": appt_total,
            "packet": appt_packet,
            "contains_ket": appt_ket,
            "examples": appt_examples,
        },
        "extras": extras,
    }
    dest = Path(__file__).with_name("weight-gaps.json")
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload["gap_kind"], ensure_ascii=False, indent=2))
    print("largest", payload["largest"][:3])
    print("appt", payload["appointment_dogs_as_cats"])
    print("extras", extras)
    print("months", payload["by_month_base_positive_kept"])


if __name__ == "__main__":
    main()
