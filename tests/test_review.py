import csv

import openpyxl

from tools.import_labels import import_labels
from tools.ingest_review import apply_review


def _mini_project(tmp_path):
    src = tmp_path / "proj"
    (src / "dict").mkdir(parents=True)
    (src / "source.yaml").write_text("{}\n", encoding="utf-8")
    (src / "filters.yaml").write_text("{}\n", encoding="utf-8")
    (src / "schema.yaml").write_text("{}\n", encoding="utf-8")
    (src / "rules.yaml").write_text("{}\n", encoding="utf-8")
    (src / "validators.yaml").write_text("{}\n", encoding="utf-8")
    with open(src / "dict" / "taxonomy.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["subbrand", "type", "holding", "brand_group", "brand", "form_type", "n"])
        w.writerow(["IZOVAT 100", "MW", "H", "BG", "IZOVAT", "slab", 1])
    return src


def test_review_dry_run_three_baskets(tmp_path):
    proj = _mini_project(tmp_path)
    xlsx = tmp_path / "reviewed.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "review_queue"
    ws.append(["_ok", "_fix_subbrand", "_fix_alias", "_note", "_item_text",
               "Subbrand", "Product name", "Type", "Brand", "_flags"])
    ws.append(["x", "", "", "ок", "плити IZOVAT 100 1000х600х100",
               "IZOVAT 100", "IZOVAT 100-100", "MW", "IZOVAT", ""])
    ws.append(["", "IZOVAT 100", "", "патерн", "плити IZOVAT 100 extra 1000х600х50",
               "", "", "MW", "IZOVAT", "low"])
    ws.append(["", "IZOVAT 100", "IZO-EXTRA", "аліас",
               "плити IZO-EXTRA 1000х600х80", "", "", "MW", "IZOVAT", ""])
    wb.save(xlsx)
    stats = apply_review(str(proj), str(xlsx), dry_run=True)
    assert stats["confirmed"] == 1
    assert stats["patterns"] == 1
    assert stats["aliases"] == 1


def test_import_labels_new_subbrand(tmp_path):
    proj = _mini_project(tmp_path)
    xlsx = tmp_path / "labels.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "labeling_queue"
    ws.append(["Subbrand", "Type", "Brand", "Form type"])
    ws.append(["NEW WOOL", "MW", "NEW", "slab"])
    ws.append(["IZOVAT 100", "MW", "IZOVAT", "slab"])
    wb.save(xlsx)
    n = import_labels(str(proj), str(xlsx), dry_run=True)
    assert n == 1
