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


def test_import_labels_alias_from_fragment(tmp_path):
    proj = _mini_project(tmp_path)
    xlsx = tmp_path / "labels.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "labeling_queue"
    ws.append(["Фрагмент (представник)", "Subbrand", "Type", "Brand", "Form type", "Alias"])
    ws.append(["Наповнювач АнімАлл деревний 2 кг", "AnimAll деревний",
               "наповнювач", "AnimAll", "деревний", ""])
    wb.save(xlsx)
    import_labels(str(proj), str(xlsx), dry_run=False)
    aliases = list(csv.DictReader((proj / "dict" / "aliases_manual.csv").open(encoding="utf-8")))
    assert aliases
    assert aliases[0]["subbrand"] == "AnimAll деревний"
    assert "деревний" in aliases[0]["alias"]
    assert aliases[0]["alias"] == "Наповнювач АнімАлл деревний"


def test_suggest_alias_stops_at_first_digit():
    from tools.import_labels import suggest_alias
    from normalizer.textnorm import fold

    alias = suggest_alias("НЕКСГАРД СПЕКТРА 7,5-15 кг")
    assert alias == "НЕКСГАРД СПЕКТРА"
    assert fold(alias) in fold("НЕКСГАРД СПЕКТРА 7,5-15 кг")
    assert suggest_alias("наповнювач 2 кг") == ""
    assert suggest_alias("New Наповнювач АнімАлл деревний 2 кг") == "Наповнювач АнімАлл деревний"


def test_suggest_alias_after_article_code():
    from tools.import_labels import suggest_alias
    from normalizer.textnorm import fold

    frag = "AnimAll 0466 миска металева 420 мл на підставці"
    alias = suggest_alias(frag)
    assert alias == "миска металева"
    assert fold(alias) in fold(frag)
    assert "0466" not in alias
    assert suggest_alias("AnimAll 0167 нашийник LED-S 40 см червоний") == "нашийник LED-S"
    assert suggest_alias("AGrizZzly 9994 Іграшка Колючий м'яч") == "AGrizZzly"
    assert "мл" not in (suggest_alias(
        "Анімалл Шампунь 250мл. для собак породи Йоркширський тер'єр, арт. 8523") or "")
    assert suggest_alias('МП СІНО Лугове ВІДБІРНЕ 200г "Мій Пухнастик"') == "МП СІНО Лугове ВІДБІРНЕ"
    assert suggest_alias(
        "AGrizZzly 0112 Плюшева іграшка Черепаха з кулькою, (20х26х9 см)"
    ) == "Плюшева іграшка Черепаха з кулькою"


def test_import_labels_skips_alias_that_hits_two_lines(tmp_path, capsys):
    proj = _mini_project(tmp_path)
    xlsx = tmp_path / "labels.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "labeling_queue"
    ws.append(["Фрагмент (представник)", "Subbrand", "Type", "Brand", "Form type", "Alias"])
    ws.append(["Наповнювач АнімАлл деревний 2 кг", "AnimAll деревний",
               "наповнювач", "AnimAll", "деревний", "Наповнювач АнімАлл"])
    ws.append(["Наповнювач АнімАлл силікагель 3,8 л", "AnimAll силікагель",
               "наповнювач", "AnimAll", "силікагель", ""])
    wb.save(xlsx)
    import_labels(str(proj), str(xlsx), dry_run=True)
    out = capsys.readouterr().out
    assert "кількох Subbrand" in out


def test_import_labels_skips_alias_that_breaks_fold(tmp_path, capsys):
    proj = _mini_project(tmp_path)
    xlsx = tmp_path / "labels.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "labeling_queue"
    ws.append(["Фрагмент (представник)", "Subbrand", "Type", "Brand", "Form type", "Alias"])
    ws.append(["НЕКСГАРД СПЕКТРА 7,5-15 кг", "NexGard Spectra",
               "ветпрепарат", "NexGard", "таблетки", "НЕКСГАРД СПЕКТРА кг"])
    wb.save(xlsx)
    import_labels(str(proj), str(xlsx), dry_run=True)
    out = capsys.readouterr().out
    assert "Нових аліасів   : 0" in out
    assert "підрядком" in out


def test_build_preview_lists_subbrands_and_unmatched():
    from normalizer.output import build_preview

    preview = build_preview(
        [{"Subbrand": "NexGard", "_item_text": "НЕКСГАРД 4-10кг", "Brand": "NexGard", "Type": "ветпрепарат"},
         {"Subbrand": "NexGard", "_item_text": "НЕКСГАРД 10-25кг"},
         {"Subbrand": "", "_item_text": "xxx"}],
        [{"Subbrand": "", "_item_text": "xxx", "_occurrences": 3},
         {"Subbrand": "NexGard", "_item_text": "fuzzy", "_occurrences": 1}],
    )
    assert preview["n_subbrands"] == 1
    assert preview["top_subbrands"][0] == ("NexGard", 2)
    assert preview["unmatched"][0]["_item_text"] == "xxx"


def test_collapse_review_unique_by_key_and_frequency():
    from normalizer.output import collapse_review

    review = [
        {"_item_text": "НЕКСГАРД СПЕКТРА 7,5-15 кг", "Subbrand": ""},
        {"_item_text": "НЕКСГАРД СПЕКТРА 7,5-15 кг", "Subbrand": ""},
        {"_item_text": "Наповнювач АнімАлл деревний 2 кг", "Subbrand": ""},
        {"_item_text": "нексгард спектра 7,5-15 кг", "Subbrand": ""},
    ]
    out = collapse_review(review)
    assert len(out) == 2
    assert out[0]["_occurrences"] == 3
    assert out[0]["_cum_share"] == 0.75
    assert out[1]["_occurrences"] == 1
    assert out[0]["_suggest_alias"] == "НЕКСГАРД СПЕКТРА"
    assert out[1]["_suggest_alias"] == "Наповнювач АнімАлл деревний"
