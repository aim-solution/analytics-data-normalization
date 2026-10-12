"""Звірка здачі adn run --full із розміткою аналітиків у тому самому xlsx.

Еталонні колонки читаються лише тут, для підрахунку. У профіль вони не йдуть.
"""
from __future__ import annotations

import json
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parents[2]
GOLD = ROOT / "data/input/Триплекс_1.xlsx"
GOLD_SHEET = "20244069_ПЗ_1"
MANUAL = (
    ROOT
    / "data/output/triplex-feed-manual-2026-10-02"
    / "Триплекс_1__run_2026-10-02_1647.xlsx"
)
POSITIVE = "Корм для тварин"
WEIGHT_TOL_KG = Decimal("0.001")

BRAND_CANON = {
    "фармина": "farmina",
    "фарміна": "farmina",
    "farmina": "farmina",
    "animall": "animall",
    "анималл": "animall",
    "анімалл": "animall",
    "хвостик": "hvostyk",
    "салютіс": "salutis",
    "салютис": "salutis",
    "salutis": "salutis",
    "моя собака": "my-dog",
    "моя кішка": "my-cat",
    "моя кишка": "my-cat",
}


def canon_brand(value) -> str:
    text = "" if value is None else str(value).strip()
    if not text:
        return ""
    folded = text.casefold().replace("ё", "е")
    return BRAND_CANON.get(folded, folded)


def as_decimal(value) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    text = str(value).replace(" ", "").replace("\u00a0", "").replace(",", ".")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def load_manual() -> dict[int, dict]:
    wb = openpyxl.load_workbook(MANUAL, read_only=True, data_only=True)
    ws = wb["normalized"]
    rows = ws.iter_rows(values_only=True)
    header = [str(h) if h is not None else "" for h in next(rows)]
    idx = {name: i for i, name in enumerate(header)}
    out = {}
    dupes = []
    for record in rows:
        if record is None or all(c is None for c in record):
            continue
        row_no = int(record[idx["Рядок"]])
        item = {
            "file": record[idx["Файл"]],
            "month": record[idx["Місяць"]],
            "year": record[idx["Рік"]],
            "hs": record[idx["Код УКТЗЕД"]],
            "type": record[idx["Type"]],
            "appointment": record[idx["Appointment"]],
            "feed": record[idx["Type of feed"]],
            "brand": record[idx["ТМ"]],
            "text": record[idx["Номенклатура"]],
            "piece": as_decimal(record[idx["Вага за штуку, кг"]]),
            "qty": as_decimal(record[idx["Кількість"]]),
            "kg": as_decimal(record[idx["Вага, кг"]]),
            "unit": record[idx["Одиниця виміру товару/ послуги"]],
            "base": as_decimal(
                record[idx["Обсяги постачання (база оподаткування) без урахування податку на додану вартість"]]
            ),
        }
        if row_no in out:
            dupes.append(row_no)
        out[row_no] = item
    wb.close()
    if dupes:
        raise SystemExit(f"дублі source_row у здачі: {dupes[:10]}")
    return out


def main() -> None:
    manual = load_manual()
    wb = openpyxl.load_workbook(GOLD, read_only=True, data_only=True)
    ws = wb[GOLD_SHEET]
    rows = ws.iter_rows(values_only=True)
    header = list(next(rows))
    pos = {name: i for i, name in enumerate(header) if name is not None}

    def cell(record, name):
        return record[pos[name]]

    gold_rows = 0
    type_counts = Counter()
    positives = 0
    positive_brand_known = 0
    kept_positives = 0
    kept_positive_brand_known = 0
    brand_match = 0
    brand_pairs = Counter()
    raw_brand_pairs = Counter()
    appointment_pairs = Counter()
    feed_pairs = Counter()
    text_mismatch = 0
    spot = []
    missed_brand = Counter()
    extra_type = Counter()
    kept_base = Decimal(0)
    positive_base = Decimal(0)
    missed_base = Decimal(0)
    extra_base = Decimal(0)
    gold_value_sum_positive = Decimal(0)
    weight_both = 0
    weight_match = 0
    weight_mismatch_kg = Decimal(0)
    weight_examples = []
    piece_both = 0
    piece_match = 0
    piece_missing_cli = 0
    piece_missing_gold = 0
    sellers = Counter()
    months = Counter()
    seen_manual = set()

    for excel_row, record in enumerate(rows, start=2):
        gold_rows += 1
        label = record[pos["Type"]]
        label_text = "" if label is None else str(label).strip()
        type_counts[label_text or "(порожньо)"] += 1
        is_positive = label_text == POSITIVE
        if is_positive:
            positives += 1
        brand = canon_brand(cell(record, "ТМ"))
        raw_brand = "" if cell(record, "ТМ") is None else str(cell(record, "ТМ")).strip()
        if is_positive and brand:
            positive_brand_known += 1
        base = as_decimal(
            cell(record, "Обсяги постачання (база оподаткування) без урахування податку на додану вартість")
        ) or Decimal(0)
        if is_positive:
            positive_base += base
            gold_value_sum_positive += as_decimal(cell(record, "Вартість, грн")) or Decimal(0)
        item = manual.get(excel_row)
        if item is None:
            if is_positive:
                missed_base += base
                missed_brand[raw_brand or "(порожня ТМ)"] += 1
            continue
        seen_manual.add(excel_row)
        sellers[str(cell(record, "Найменування/ПІБ (Продавець)") or "").strip()] += 1
        months[(item["year"], item["month"])] += 1
        kept_base += item["base"] or Decimal(0)
        if str(item["text"] or "") != str(cell(record, "Номенклатура товарів/послуг") or ""):
            text_mismatch += 1
        if is_positive and kept_positives + 1 in (1, 30000, 60000):
            spot.append({
                "row": excel_row,
                "text_match": str(item["text"] or "") == str(cell(record, "Номенклатура товарів/послуг") or ""),
                "cli_brand": item["brand"],
                "gold_brand": raw_brand,
                "snippet": str(item["text"] or "")[:80],
            })
        if not is_positive:
            extra_type[label_text or "(порожньо)"] += 1
            extra_base += item["base"] or Decimal(0)
            continue
        kept_positives += 1
        appointment_pairs[(
            "" if cell(record, "Appointment") is None else str(cell(record, "Appointment")).strip(),
            "" if item["appointment"] is None else str(item["appointment"]).strip(),
        )] += 1
        feed_pairs[(
            "" if cell(record, "Type of feed") is None else str(cell(record, "Type of feed")).strip(),
            "" if item["feed"] is None else str(item["feed"]).strip(),
        )] += 1
        raw_brand_pairs[(raw_brand, "" if item["brand"] is None else str(item["brand"]).strip())] += 1
        if brand:
            kept_positive_brand_known += 1
            brand_pairs[(brand, canon_brand(item["brand"]))] += 1
            if brand == canon_brand(item["brand"]):
                brand_match += 1
        gold_kg = as_decimal(cell(record, "Вага, кг"))
        if gold_kg is not None and item["kg"] is not None:
            weight_both += 1
            delta = item["kg"] - gold_kg
            if abs(delta) <= WEIGHT_TOL_KG:
                weight_match += 1
            else:
                weight_mismatch_kg += delta
                if len(weight_examples) < 5:
                    weight_examples.append({
                        "row": excel_row,
                        "gold_kg": str(gold_kg),
                        "cli_kg": str(item["kg"]),
                        "delta_kg": str(delta),
                        "brand": item["brand"],
                        "snippet": str(item["text"] or "")[:90],
                    })
        gold_piece = as_decimal(cell(record, "Вага за штуку, кг"))
        if gold_piece is None:
            piece_missing_gold += 1
        if item["piece"] is None:
            piece_missing_cli += 1
        if gold_piece is not None and item["piece"] is not None:
            piece_both += 1
            if abs(item["piece"] - gold_piece) <= WEIGHT_TOL_KG:
                piece_match += 1

    wb.close()
    orphan = sorted(set(manual) - seen_manual)

    def money(value: Decimal) -> str:
        return f"{value.quantize(Decimal('0.01'))}"

    payload = {
        "gold_rows": gold_rows,
        "manual_rows": len(manual),
        "orphan_manual_rows": orphan[:10],
        "orphan_count": len(orphan),
        "type_counts": type_counts.most_common(),
        "positives": positives,
        "kept_positives": kept_positives,
        "recall": kept_positives / positives if positives else None,
        "extra_type": extra_type.most_common(),
        "extra_rows": sum(extra_type.values()),
        "missed_positives": positives - kept_positives,
        "missed_brand": missed_brand.most_common(12),
        "positive_brand_known": positive_brand_known,
        "kept_positive_brand_known": kept_positive_brand_known,
        "brand_match": brand_match,
        "brand_accuracy": (
            brand_match / kept_positive_brand_known if kept_positive_brand_known else None
        ),
        "brand_pairs": brand_pairs.most_common(20),
        "raw_brand_pairs": raw_brand_pairs.most_common(20),
        "appointment_pairs": appointment_pairs.most_common(12),
        "feed_pairs": feed_pairs.most_common(12),
        "text_mismatch": text_mismatch,
        "spot": spot,
        "kept_base": money(kept_base),
        "positive_base": money(positive_base),
        "missed_base": money(missed_base),
        "extra_base": money(extra_base),
        "gold_value_sum_positive": money(gold_value_sum_positive),
        "base_delta_kept_minus_positive": money(kept_base - positive_base),
        "weight_both": weight_both,
        "weight_match": weight_match,
        "weight_mismatch": weight_both - weight_match,
        "weight_mismatch_kg": str(weight_mismatch_kg),
        "weight_examples": weight_examples,
        "piece_both": piece_both,
        "piece_match": piece_match,
        "piece_missing_cli_on_kept_positive_path": piece_missing_cli,
        "piece_missing_gold_on_kept_positive_path": piece_missing_gold,
        "sellers": sellers.most_common(5),
        "months": [
            {"year": y, "month": m, "rows": n}
            for (y, m), n in sorted(months.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1])))
        ],
    }
    dest = Path(__file__).with_name("metrics.json")
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(dest)
    print("gold", gold_rows, "manual", len(manual), "positives", positives, "kept", kept_positives)
    print("brand", brand_match, "/", kept_positive_brand_known)
    print("weight", weight_match, "/", weight_both, "delta", weight_mismatch_kg)
    print("base kept", money(kept_base), "positive", money(positive_base))


if __name__ == "__main__":
    main()
