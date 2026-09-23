import openpyxl

from tools.evaluate import evaluate


def _sheet(ws, rows):
    for r in rows:
        ws.append(r)


def test_evaluate_four_blocks(tmp_path):
    gold = tmp_path / "gold.xlsx"
    pred = tmp_path / "pred.xlsx"
    hdr = ["KD", "Date", "Month", "HS Code", "Type",
           "Country of Producer/ Destination", "Producer holding",
           "Brand group", "Brand", "Subbrand", "Form type", "Product name",
           "prod(sales)/ imp/exp", "Thickness, mm"]
    from datetime import date
    d = date(2024, 12, 1)
    gold_rows = [
        hdr,
        [1, d, 12, 6806100000, "MW", "UA", "H", "BG", "IZOVAT",
         "IZOVAT 100", "slab", "IZOVAT 100-100", "Import", 100],
        [1, d, 12, 6806100000, "MW", "UA", "H", "BG", "IZOVAT",
         "IZOVAT 50", "slab", "IZOVAT 050", "Import", 50],
    ]
    pred_rows = [
        hdr + ["_confidence"],
        [1, d, 12, 6806100000, "MW", "UA", "H", "BG", "IZOVAT",
         "IZOVAT 100", "slab", "IZOVAT 100-100", "Import", 100, 0.9],
        [1, d, 12, 6806100000, "MW", "PL", "H", "BG", "IZOVAT",
         "IZOVAT 50", "slab", "IZOVAT 50", "Import", 50, 0.8],
    ]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "AIM_market_monitoring_2024"
    _sheet(ws, gold_rows)
    wb.save(gold)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "normalized"
    _sheet(ws, pred_rows)
    wb.save(pred)

    r = evaluate(str(gold), "AIM_market_monitoring_2024", str(pred), 12)
    assert r["shared_decls"] == 1
    assert r["decl_recall"] == 1.0
    assert r["item_f1"] == 1.0
    assert 0 < r["name_f1"] < 1
    assert "Type" in r["field_accuracy"]
    assert r["field_accuracy"]["Type"] == 1.0
    assert r["field_accuracy"]["Country of Producer/ Destination"] == 0.5
