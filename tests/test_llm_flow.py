from __future__ import annotations

import re

from openpyxl import Workbook

from adn.init_market import (
    bootstrap_raw_dataset,
    dump_market_yaml,
)
from adn.llm import (
    MockLLM,
    UsageTracker,
    estimate_fill_tokens,
    estimate_tokens,
)
from adn.market import Field, load_market
from adn.parse import FixRow
from adn.sync_yaml import sync_market_yaml


def test_usage_tracker_and_cost(monkeypatch):
    tracker = UsageTracker()
    assert tracker.summary() == "не використовувався"

    tracker.add(1000, 200, 1.25)
    assert tracker.requests == 1
    assert tracker.prompt_tokens == 1000
    assert tracker.candidates_tokens == 200
    assert tracker.total_tokens == 1200
    assert tracker.duration_sec == 1.25

    # Без ціни в env
    s = tracker.summary()
    assert "1 викликів" in s
    assert "1,000 токенів" in s
    assert "~$" not in s

    # З ціною в env
    monkeypatch.setenv("VERTEX_PRICE_INPUT_1M", "0.20")
    monkeypatch.setenv("VERTEX_PRICE_OUTPUT_1M", "0.80")
    s_cost = tracker.summary()
    assert "~$" in s_cost
    # cost = (1000 * 0.20 + 200 * 0.80) / 1_000_000 = (200 + 160) / 1_000_000 = 0.00036
    assert "~$0.0004" in s_cost


def test_offline_token_estimators():
    t = estimate_tokens("Корм для тварин сухий Farmina 2kg")
    assert t > 0

    items = [
        ("Опис товару 1", [Field(name="Type", kind="values", values=["A", "B"])]),
        ("Опис товару 2", [Field(name="ТМ", kind="brand")]),
    ]
    p_tok, c_tok, calls = estimate_fill_tokens(items, batch_size=15)
    assert p_tok > 0
    assert c_tok > 0
    assert calls == 1


def test_bootstrap_raw_dataset_with_llm(tmp_path):
    # Створюємо сирий файл (без розмітки аналітика)
    wb = Workbook()
    ws = wb.active
    ws.title = "ПЗ_1"
    ws.append(["Номенклатура товарів/послуг", "Код УКТЗЕД", "Сума, грн"])

    # 15 рядків з товарами двох категорій і бренду
    for _ in range(8):
        ws.append(["Корм сухий Farmina N&D для собак 2кг", "2309101100", 450])
    for _ in range(7):
        ws.append(["Корм вологий Farmina консерви для котів 400г", "2309101100", 85])

    raw_path = tmp_path / "raw.xlsx"
    wb.save(raw_path)

    # MockLLM відповідає на:
    # 1. Запит структури схеми (RAW_INIT_PROMPT)
    # 2. Запит псевдорозмітки кластерів (RAW_PSEUDO_LABEL_PROMPT)
    mock_llm = MockLLM(responses={
        "проаналізувати ці описи і запропонувати структуру": {
            "title": "Зоотовари",
            "include": "корм|farmina",
            "fields": [
                {"name": "ТМ", "kind": "brand", "candidates": ["Farmina"]},
                {"name": "Type", "kind": "values", "values": ["Сухий", "Вологий"]},
            ],
        },
        "розмітити зразок товарних описів для автоматичного виведення": {
            "0": {"Type": "Сухий"},
            "1": {"Type": "Вологий"},
        },
    })

    b_data = bootstrap_raw_dataset(
        path=raw_path,
        sheet="ПЗ_1",
        description="Номенклатура товарів/послуг",
        hs_code="Код УКТЗЕД",
        keep=["Сума, грн"],
        sample_descriptions=[],
        llm=mock_llm,
        fields_hint=["Type"],
    )

    assert b_data.proposal.title == "Зоотовари"
    assert b_data.include == "корм|farmina"
    assert "230910" in b_data.hs_codes

    # Перевірка виявлення брендів
    brand_f = next(f for f in b_data.fields if f.name == "ТМ")
    assert "Farmina" in brand_f.known

    # Перевірка індукції keywords для Type
    type_f = next(f for f in b_data.fields if f.name == "Type")
    assert "Сухий" in type_f.values
    assert "Вологий" in type_f.values
    assert len(type_f.keywords) > 0

    # Перевірка серіалізації в YAML
    yaml_txt = dump_market_yaml(b_data)
    out_yaml = tmp_path / "market.yaml"
    out_yaml.write_text(yaml_txt, encoding="utf-8")

    m = load_market(out_yaml)
    assert m.title == "Зоотовари"
    m_type = next(f for f in m.fields if f.name == "Type")
    assert m_type.keywords
    assert "Сухий" in m_type.keywords or "Вологий" in m_type.keywords


def test_sync_yaml_with_llm_alias_discovery(tmp_path):
    from adn.init_market import ColumnSpec, MarketBootstrapData, MarketSchemaProposal, dump_market_yaml

    # Ринок з брендом Farmina без суббренду Cibau
    proposal = MarketSchemaProposal(
        title="Зоотовари",
        sheet="Sheet1",
        description="Опис",
        hs_code=None,
        keep=[],
        fields=[ColumnSpec(name="ТМ", kind="brand")],
    )
    b_data = MarketBootstrapData(
        proposal=proposal,
        hs_codes=[],
        fields=[Field(name="ТМ", kind="brand", known={"Farmina": ["Farmina", "Фарміна"]})],
        rows_scanned=10,
        positive_rows=0,
        split=False,
        include="корм",
        mode="raw",
    )
    yaml_file = tmp_path / "market.yaml"
    yaml_file.write_text(dump_market_yaml(b_data), encoding="utf-8")

    m = load_market(yaml_file)

    # Правка користувача: опис містить Cibau, користувач призначив Farmina
    fixes = {
        "cl1": FixRow(
            fields={"ТМ": "Farmina"},
            representative="Корм Cibau sensitive fish 2.5kg",
        ),
    }

    # MockLLM підказує суббренд Cibau
    mock_llm = MockLLM(responses={
        "Цільовий бренд": {"alias": "Cibau"},
    })

    report = sync_market_yaml(m, fixes, llm=mock_llm)
    assert report.added_count == 1
    assert report.added[0].alias == "Cibau"


def test_bootstrap_raw_dataset_llm_refines_offline_core_on_sections(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.title = "data"
    ws.append(["Номенклатура", "УКТЗЕД", "Сума"])

    # 10 profiles of different shapes
    for s in ["U", "Z", "С", "Омега"]:
        ws.append([f"{s}-профіль 1,5 мм т(32х200х32 3,000м.)", "7216910000", 300])
    for _ in range(5):
        ws.append(["Металопрофіль ТП 20 СО поліестер 0,7 мм", "7216910000", 150])

    fpath = tmp_path / "raw.xlsx"
    wb.save(fpath)

    # LLM tries to return an overfitted include and duplicate length/shape fields
    mock_llm = MockLLM(responses={
        "проаналізувати ці описи і запропонувати структуру": {
            "title": "Гнуті сталеві профілі",
            "include": r"[UZ]-профіль \d+,\d+ мм т\(\d+х\d+х\d+ \d+,\d+м\.\)",
            "fields": [
                {"name": "Тип профілю", "kind": "values", "values": ["Z-профіль", "U-профіль"]},
                {"name": "Розміри перерізу", "kind": "section", "shapes": {"U": "(?i)^U", "Z": "(?i)^Z"}, "dims": ["d1, m"]},
                {"name": "Довжина", "kind": "length_m"},
                {"name": "ТМ", "kind": "brand", "candidates": ["ТПК"]},
                {"name": "Покриття", "kind": "values", "values": ["Оцинкований", "Поліестер"]},
            ],
        },
    })

    b_data = bootstrap_raw_dataset(
        path=fpath,
        sheet="data",
        description="Номенклатура",
        hs_code="УКТЗЕД",
        keep=["Сума"],
        sample_descriptions=[],
        llm=mock_llm,
    )

    # Title is refined by LLM
    assert b_data.proposal.title == "Гнуті сталеві профілі"

    # Overfitted include from LLM must be rejected in favor of the clean structural pattern
    assert not re.search(r"\\d\+", b_data.include)
    rx = re.compile(b_data.include, re.I)
    assert rx.search("U-профіль 1,5 мм т(32х200х32 3,000м.)")
    assert rx.search("Омега-профіль 1,00 мм т(20х20х40х20х20 3,000м.)")
    assert not rx.search("Металопрофіль ТП 20 СО поліестер 0,7 мм")

    # Duplicate fields (Тип профілю, Довжина, Розміри перерізу) must be removed
    names = [f.name for f in b_data.fields]
    assert "Тип профілю" not in names
    assert "Довжина" not in names
    assert "Розміри перерізу" not in names

    # Useful new fields from LLM and canonical section must be kept
    assert "ТМ" in names
    assert "Покриття" in names
    assert "section" in names

    sec_f = next(f for f in b_data.fields if f.name == "section")
    # All discovered shapes must be retained (not just U and Z from LLM)
    assert "Омега" in sec_f.extra["shapes"]
    assert "С" in sec_f.extra["shapes"]

