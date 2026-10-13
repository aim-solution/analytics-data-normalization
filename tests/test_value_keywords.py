"""Чернетка keywords з еталонної пари опис + мітка."""
import re
from pathlib import Path

from openpyxl import Workbook

from adn.init_market import (
    ColumnSpec,
    MarketSchemaProposal,
    dump_market_yaml,
    scan_gold_dataset,
)
from adn.keywords import apply_keywords
from adn.llm import MockLLM
from adn.market import load_market
from adn.value_keywords import induce_value_keywords


def _pairs(rows):
    return [(desc, label, brand) for desc, label, brand in rows]


def test_inflection_stems_and_brand_token_rejected():
    rows = []
    for _ in range(10):
        rows.append(("AnimAll snow собак сухий 10 кг", "Собаки", "AnimAll"))
        rows.append(("Rex line собак вологий 12 кг", "Собаки", "Rex"))
        rows.append(("Murr котів сухий 2 кг", "Коти", "Murr"))
        rows.append(("Kit котів вологий пауч", "Коти", "Kit"))
    got = induce_value_keywords(_pairs(rows))
    assert "Собаки" in got.keywords
    assert "Коти" in got.keywords
    assert "собак" in got.keywords["Собаки"]
    assert "кот" in got.keywords["Коти"]
    assert "animall" not in got.keywords["Собаки"].lower()
    assert got.default is None
    assert got.per_label["Собаки"][0] == 20
    assert got.per_label["Коти"][0] == 20


def test_specific_class_wins_overlap():
    rows = []
    for _ in range(10):
        rows.append(("Alpha сухий мішок", "Сухий", "Alpha"))
        rows.append(("Beta сухий мішок", "Сухий", "Beta"))
        rows.append(("Gamma вологий пауч", "Вологий", "Gamma"))
        rows.append(("Delta вологий пауч", "Вологий", "Delta"))
    # Один вологий опис також містить основу сухого класу.
    mixed = "Gamma вологий сухий пауч"
    rows.append((mixed, "Вологий", "Gamma"))
    got = induce_value_keywords(_pairs(rows))
    assert re.search(got.keywords["Вологий"], mixed, re.I)
    assert re.search(got.keywords["Сухий"], "Alpha сухий мішок", re.I)
    assert not re.search(got.keywords["Сухий"], mixed, re.I)
    assert got.per_label["Вологий"] == (21, 21)
    assert got.per_label["Сухий"] == (20, 20)


def test_residual_class_stays_without_pattern():
    rows = []
    for _ in range(10):
        rows.append(("AnimAll собак сухий", "Корм", "AnimAll"))
        rows.append(("Rex собак сухий", "Корм", "Rex"))
        rows.append(("Murr котів вологий", "Корм", "Murr"))
        rows.append(("Kit котів вологий", "Корм", "Kit"))
        rows.append(("Vita крейда папуг", "Інше", "Vita"))
        rows.append(("Stone пісок гризун", "Інше", "Stone"))
    got = induce_value_keywords(_pairs(rows))
    assert "Корм" in got.keywords
    assert "Інше" not in got.keywords
    assert "Інше" in got.uncovered_labels
    assert got.warning == ""


def test_dominant_label_becomes_default():
    rows = [("альфа браво", "Так", "A") for _ in range(50)]
    rows.append(("альфа браво", "Ні", "B"))
    got = induce_value_keywords(_pairs(rows))
    assert got.default == "Так"
    assert got.keywords == {}
    assert "default" in got.note


def test_short_class_word_survives_one_brand_but_line_name_does_not():
    rows = []
    for _ in range(10):
        rows.append(("МаркаА дог cibauxx", "А", "МаркаА"))
        rows.append(("МаркаБ собак", "А", "МаркаБ"))
        rows.append(("МаркаА собак", "А", "МаркаА"))
        rows.append(("МаркаА кет", "Б", "МаркаА"))
        rows.append(("МаркаБ котів", "Б", "МаркаБ"))
    got = induce_value_keywords(_pairs(rows))
    dog = set(got.keywords["А"].split("|"))
    cat = set(got.keywords["Б"].split("|"))
    assert r"\bдог" in dog
    assert r"\bсобак" in dog
    assert not any("cibauxx" in part for part in dog)
    assert not any("марка" in part for part in dog)
    assert r"\bкет" in cat or r"\bкотів" in cat


def test_identical_text_does_not_invent_keywords():
    rows = []
    for _ in range(10):
        rows.append(("однаковий опис товару", "А", "A"))
        rows.append(("однаковий опис товару", "Б", "B"))
    got = induce_value_keywords(_pairs(rows))
    assert got.keywords == {}
    assert got.default is None
    assert got.warning


def test_extra_stem_must_occur_and_survive_stats():
    rows = []
    for _ in range(10):
        rows.append(("AnimAll abcdefgAAA", "Собаки", "AnimAll"))
        rows.append(("Rex abcdefgBBB", "Собаки", "Rex"))
        rows.append(("AnimAll собак", "Собаки", "AnimAll"))
        rows.append(("Rex собак", "Собаки", "Rex"))
        rows.append(("Murr abcdefYYYY котів", "Коти", "Murr"))
        rows.append(("Kit котів", "Коти", "Kit"))
    plain = induce_value_keywords(_pairs(rows))
    dog_parts = set(plain.keywords["Собаки"].split("|"))
    assert r"\babcdefg" not in dog_parts
    enriched = induce_value_keywords(_pairs(rows), extra_stems={
        "Собаки": ["abcdefg", "qqqnotreal"],
    })
    dog_parts = set(enriched.keywords["Собаки"].split("|"))
    assert r"\babcdefg" in dog_parts
    assert not any("qqqnotreal" in part for part in dog_parts)


def _gold_book(path: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "2024_ПЗ_1"
    ws.append([
        "Номенклатура товарів/послуг", "Код УКТЗЕД", "ТМ",
        "Appointment", "Type of feed", "Type",
    ])
    block = []
    for _ in range(10):
        block.extend([
            ["AnimAll snow собак сухий 10 кг", "2309101100", "AnimAll", "Собаки", "Сухий", "Корм"],
            ["Rex line собак вологий 12 кг", "2309101100", "Rex", "Собаки", "Вологий", "Корм"],
            ["Murr котів сухий 2 кг", "2309101100", "Murr", "Коти", "Сухий", "Корм"],
            ["Kit котів вологий пауч", "2309101100", "Kit", "Коти", "Вологий", "Корм"],
            ["Vita крейда папуг", "2309101100", "Vita", None, None, "Інше"],
            ["Stone пісок гризун", "2309101100", "Stone", None, None, "Інше"],
        ])
    for row in block:
        ws.append(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def test_scan_gold_writes_keywords_parse_can_apply(tmp_path):
    gold = _gold_book(tmp_path / "gold.xlsx")
    proposal = MarketSchemaProposal(
        title="Корм",
        sheet="2024_ПЗ_1",
        description="Номенклатура товарів/послуг",
        hs_code="Код УКТЗЕД",
        keep=[],
        fields=[
            ColumnSpec(name="ТМ", kind="brand"),
            ColumnSpec(name="Appointment", kind="values"),
            ColumnSpec(name="Type of feed", kind="values"),
            ColumnSpec(name="Type", kind="values"),
        ],
    )
    data = scan_gold_dataset(gold, proposal, min_brand_count=1)
    app = next(f for f in data.fields if f.name == "Appointment")
    feed = next(f for f in data.fields if f.name == "Type of feed")
    kind = next(f for f in data.fields if f.name == "Type")
    assert "собак" in app.keywords["Собаки"]
    assert "animall" not in app.keywords["Собаки"].lower()
    assert "волог" in feed.keywords["Вологий"]
    assert "сух" in feed.keywords["Сухий"]
    assert "Корм" in kind.keywords
    assert "Інше" not in kind.keywords

    out = tmp_path / "market.yaml"
    out.write_text(dump_market_yaml(data), encoding="utf-8")
    market = load_market(out)
    values, sources, _ = apply_keywords("Новий опис собак сухий 3 кг", market.fields)
    assert values["Appointment"] == "Собаки"
    assert values["Type of feed"] == "Сухий"
    assert values["Type"] == "Корм"
    assert sources["Appointment"] == "keyword"
    other, _, _ = apply_keywords("крейда папуг без ознак", market.fields)
    assert "Appointment" not in other
    assert "Type" not in other


def test_llm_stem_is_kept_only_when_gold_agrees(tmp_path):
    gold = _gold_book(tmp_path / "gold.xlsx")
    # Додати спільний префікс, який автоіндекс ріже на 6 літерах, а модель дає 7.
    import openpyxl
    wb = openpyxl.load_workbook(gold)
    ws = wb.active
    for row in ws.iter_rows(min_row=2, max_col=6):
        desc = str(row[0].value or "")
        label = row[3].value
        brand = row[2].value
        if label == "Собаки" and brand == "AnimAll":
            row[0].value = desc.replace("собак", "abcdefgAAA")
        elif label == "Собаки":
            row[0].value = desc.replace("собак", "abcdefgBBB")
        elif label == "Коти":
            row[0].value = desc + " abcdefYYYY"
    wb.save(gold)

    proposal = MarketSchemaProposal(
        title="Корм",
        sheet="2024_ПЗ_1",
        description="Номенклатура товарів/послуг",
        hs_code="Код УКТЗЕД",
        keep=[],
        fields=[
            ColumnSpec(name="ТМ", kind="brand"),
            ColumnSpec(name="Appointment", kind="values"),
        ],
    )
    llm = MockLLM(responses={
        "стійкої основи": {
            "Appointment": {
                "Собаки": ["abcdefg", "qqqnotreal"],
            },
        },
    })
    data = scan_gold_dataset(gold, proposal, min_brand_count=1, llm=llm)
    app = next(f for f in data.fields if f.name == "Appointment")
    parts = set(app.keywords["Собаки"].split("|"))
    assert r"\babcdefg" in parts
    assert not any("qqqnotreal" in part for part in parts)
