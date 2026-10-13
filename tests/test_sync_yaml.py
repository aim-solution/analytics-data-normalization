from pathlib import Path

from openpyxl import Workbook

from adn.market import load_market
from adn.parse import FixRow, load_fixes
from adn.sync_yaml import extract_alias, propose_aliases, sync_market_yaml

MARKET = """\
title: Test
input:
  sheet: 0
  description: Опис
market:
  hs_codes: []
  include: ""
  exclude: ""
split: false
fields:
  ТМ:
    kind: brand
    # бренди з накладної
    known:
      Фармина: [Фарміна, Фармина, Farmina]
      AnimAll: [AnimAll]
      Royal Canin: [Royal Canin]
  Type:
    values: [Корм]
"""


def _write_market(tmp_path: Path) -> Path:
    path = tmp_path / "market.yaml"
    path.write_text(MARKET, encoding="utf-8")
    return path


def _unique_xlsx(path: Path, rows: list[tuple[str, str, str]]) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "unique"
    ws.append(["Представник", "ТМ", "_cluster"])
    for representative, brand, key in rows:
        ws.append([representative, brand, key])
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def test_extract_alias_window():
    assert extract_alias("Whiskas пауч для котів", "Whiskas") == "Whiskas"
    assert extract_alias(
        "Royel Canin Super Premium Adult Dog Food", "Royal Canin"
    ) == "Royel Canin"
    assert extract_alias("Корм для собак 10 кг", "Whiskas") is None
    # Транслітерація та фонетичне зіставлення (кирилиця <-> латиниця)
    assert extract_alias("Корм Віскас з куркою для котів", "Whiskas") == "Віскас"
    assert extract_alias("Farmina N&D корм для котів", "Фармина") == "Farmina"
    assert extract_alias("Роял Канін Міні Едалт 800г", "Royal Canin") == "Роял Канін"
    assert extract_alias("Корм Пуріна Про План 3кг", "Purina") == "Пуріна"


def test_known_brand_not_duplicated(tmp_path):
    path = _write_market(tmp_path)
    m = load_market(path)
    fixes = {
        "c1": FixRow(
            fields={"ТМ": "Фармина"},
            representative="Фарміна дог сух FUN DOG ADULT 20 kg",
        )
    }
    report = propose_aliases(m, fixes)
    assert report.added == []
    assert report.skipped and report.skipped[0].reason == "вже відомо"


def test_new_spelling_appended(tmp_path):
    path = _write_market(tmp_path)
    m = load_market(path)
    fixes = {
        "c1": FixRow(
            fields={"ТМ": "Royal Canin"},
            representative="Royel Canin Super Premium Adult Dog Food",
        )
    }
    report = sync_market_yaml(m, fixes)
    assert [(a.brand, a.alias) for a in report.added] == [("Royal Canin", "Royel Canin")]
    text = path.read_text(encoding="utf-8")
    assert "Royal Canin: [Royal Canin, Royel Canin]" in text
    assert "# бренди з накладної" in text


def test_new_brand_creates_known_key(tmp_path):
    path = _write_market(tmp_path)
    m = load_market(path)
    fixes = {
        "c1": FixRow(fields={"ТМ": "Whiskas"}, representative="Whiskas пауч для котів"),
    }
    report = sync_market_yaml(m, fixes)
    assert [(a.brand, a.alias) for a in report.added] == [("Whiskas", "Whiskas")]
    text = path.read_text(encoding="utf-8")
    assert "Whiskas: [Whiskas]" in text
    assert "# бренди з накладної" in text
    assert "AnimAll: [AnimAll]" in text


def test_foreign_alias_skipped(tmp_path):
    path = _write_market(tmp_path)
    m = load_market(path)
    fixes = {
        "c1": FixRow(
            fields={"ТМ": "Royal Canim"},
            representative="Royal Canin Super Premium Adult Dog Food",
        )
    }
    report = propose_aliases(m, fixes)
    assert report.added == []
    assert report.skipped and report.skipped[0].reason == "чужий аліас"


def test_no_similar_word_skipped(tmp_path):
    path = _write_market(tmp_path)
    m = load_market(path)
    fixes = {
        "c1": FixRow(fields={"ТМ": "Whiskas"}, representative="Корм для собак 10 кг"),
    }
    report = propose_aliases(m, fixes)
    assert report.added == []
    assert report.skipped and report.skipped[0].reason == "немає схожого слова"


def test_comments_stay_after_sync(tmp_path):
    path = _write_market(tmp_path)
    m = load_market(path)
    sync_market_yaml(
        m,
        {"c1": FixRow(fields={"ТМ": "Whiskas"}, representative="Whiskas пауч для котів")},
    )
    text = path.read_text(encoding="utf-8")
    assert "# бренди з накладної" in text
    assert "Фармина: [Фарміна, Фармина, Farmina]" in text
    assert text.index("# бренди з накладної") < text.index("Whiskas: [Whiskas]")


def test_load_fixes_returns_representative(tmp_path, tiny_market):
    xlsx = _unique_xlsx(
        tmp_path / "prev.xlsx",
        [("Whiskas пауч для котів", "Whiskas", "cl-1")],
    )
    m = load_market(tiny_market)
    rows = load_fixes(xlsx, m)
    assert "cl-1" in rows
    assert rows["cl-1"].representative == "Whiskas пауч для котів"
    assert rows["cl-1"].fields["ТМ"] == "Whiskas"


def test_second_sync_does_not_duplicate(tmp_path):
    path = _write_market(tmp_path)
    m = load_market(path)
    fixes = {
        "c1": FixRow(fields={"ТМ": "Whiskas"}, representative="Whiskas пауч для котів"),
    }
    sync_market_yaml(m, fixes)
    m = load_market(path)
    report = sync_market_yaml(m, fixes)
    assert report.added == []
    assert path.read_text(encoding="utf-8").count("Whiskas: [Whiskas]") == 1


def test_known_empty_mapping_cleaned(tmp_path):
    import yaml

    raw = """\
title: Test
input:
  sheet: 0
  description: Опис
market:
  hs_codes: []
split: false
fields:
  ТМ:
    kind: brand
    known: {}
"""
    path = tmp_path / "empty_known.yaml"
    path.write_text(raw, encoding="utf-8")
    m = load_market(path)
    fixes = {
        "c1": FixRow(fields={"ТМ": "Whiskas"}, representative="Whiskas пауч"),
    }
    sync_market_yaml(m, fixes)
    reloaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert reloaded["fields"]["ТМ"]["known"]["Whiskas"] == ["Whiskas"]


def test_brackets_stripped_from_alias():
    assert extract_alias("Корм [Whiskas] для котів", "Whiskas") == "Whiskas"
    assert extract_alias("Корм (Whiskas) для котів", "Whiskas") == "Whiskas"


def test_multiword_brand_prefix_extracted():
    assert extract_alias(
        "Hills Adult 10kg",
        "Hill's Science Plan",
    ) == "Hills"
    assert extract_alias(
        "Royal для собак",
        "Royal Canin",
    ) == "Royal"
