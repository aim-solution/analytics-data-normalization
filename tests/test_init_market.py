"""Тести для команди ініціалізації ринку з еталону (adn init)."""
import re
from collections import Counter
from pathlib import Path

from openpyxl import Workbook
from typer.testing import CliRunner

from adn.cli import app
from adn.init_market import (
    ColumnSpec,
    MarketSchemaProposal,
    detect_dataset_mode,
    draft_title_and_include,
    dump_market_yaml,
    is_customs_source,
    is_monitoring_source,
    propose_schema_with_llm,
    scan_gold_dataset,
    select_hs_prefixes,
    select_keep_columns,
)
from adn.market import load_market
from adn.read import guess_description

runner = CliRunner()


def _make_gold_xlsx(path: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "2024_ПЗ_1"
    # Сирі колонки + колонки розмітки аналітика
    ws.append([
        "Дата виписки",
        "Код УКТЗЕД",
        "Номенклатура товарів/послуг",
        "Кількість",
        "Ціна",
        "ТМ",
        "Appointment",
        "Type of feed",
        "Вага за штуку, кг",
    ])
    rows = [
        ["2024-01-01", "2309101100", "Корм для собак Farmina 10 кг", 1, 100, "Фармина", "Собаки", "Сухий", 10.0],
        ["2024-01-02", "2309101100", "Farmina сухий корм для котів 1.5 кг", 2, 50, "Фармина", "Коти", "Сухий", 1.5],
        ["2024-01-03", "2309109000", "AnimAll консерви пауч 0.1 кг для котів", 5, 20, "AnimAll", "Коти", "Вологий", 0.1],
        ["2024-01-04", "2309109000", "Анималл ласощі для котів 0.05 кг", 10, 15, "AnimAll", "Коти", "Сухий", 0.05],
        ["2024-01-05", "1101000000", "Борошно пшеничне", 1, 20, None, None, None, None],
    ]
    for r in rows:
        ws.append(r)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def test_heuristic_schema_proposal():
    headers = [
        "Дата виписки", "Код УКТЗЕД", "Номенклатура товарів/послуг",
        "Сума ПДВ", "ТМ", "Appointment", "Вага за штуку, кг",
    ]
    sample = [["2024-01-01", "230910", "Корм Farmina 10 кг", 20, "Фармина", "Собаки", 10.0]]
    proposal = propose_schema_with_llm(headers, sample, "sheet1", llm=None)
    assert proposal.description == "Номенклатура товарів/послуг"
    assert proposal.hs_code == "Код УКТЗЕД"
    assert "Дата виписки" in proposal.keep
    assert "Сума ПДВ" not in proposal.keep

    kinds = {f.name: f.kind for f in proposal.fields}
    assert kinds.get("ТМ") == "brand"
    assert kinds.get("Appointment") == "values"
    assert kinds.get("Вага за штуку, кг") == "weight_kg"
    assert "Сума ПДВ" not in kinds


def test_schema_falls_back_when_requests_missing(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def hide_requests(name, *args, **kwargs):
        if name == "requests" or name.startswith("requests."):
            raise ModuleNotFoundError("No module named 'requests'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", hide_requests)

    class VertexLike:
        name = "vertex"
        endpoint = "https://example.invalid"
        project = "p"
        location = "us-central1"
        model = "gemini"
        timeout = 1

        def _token(self):
            raise AssertionError("токен не потрібен, якщо requests немає")

    proposal = propose_schema_with_llm(
        ["Номенклатура товарів/послуг", "ТМ"],
        [["Корм Farmina 10 кг", "Фармина"]],
        "sheet1",
        llm=VertexLike(),
    )
    assert proposal.description == "Номенклатура товарів/послуг"
    assert any(f.name == "ТМ" for f in proposal.fields)


def test_get_llm_vertex_without_requests(monkeypatch):
    import builtins

    import pytest

    from adn.llm import get_llm

    monkeypatch.setenv("LLM_PROVIDER", "vertex")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    real_import = builtins.__import__

    def hide_requests(name, *args, **kwargs):
        if name == "requests" or name.startswith("requests."):
            raise ModuleNotFoundError("No module named 'requests'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", hide_requests)
    with pytest.raises(RuntimeError, match=r"requests"):
        get_llm()


def test_cli_init_ignores_provider_without_llm_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "vertex")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    gold_path = _make_gold_xlsx(tmp_path / "gold.xlsx")
    out_yaml = tmp_path / "gold.yaml"
    res = runner.invoke(app, ["init", str(gold_path), "-o", str(out_yaml)])
    assert res.exit_code == 0, res.stdout
    assert "пакет requests не встановлено" not in res.stdout
    assert out_yaml.exists()


def test_cli_init_llm_fails_without_requests(tmp_path, monkeypatch):
    import builtins

    monkeypatch.setenv("LLM_PROVIDER", "vertex")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    real_import = builtins.__import__

    def hide_requests(name, *args, **kwargs):
        if name == "requests" or name.startswith("requests."):
            raise ModuleNotFoundError("No module named 'requests'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", hide_requests)
    gold_path = _make_gold_xlsx(tmp_path / "gold.xlsx")
    out_yaml = tmp_path / "gold.yaml"
    res = runner.invoke(app, ["init", str(gold_path), "-o", str(out_yaml), "--llm"])
    assert res.exit_code == 2, res.stdout
    assert "пакет requests не встановлено" in res.stdout
    assert not out_yaml.exists()


def test_scan_gold_dataset_and_dump(tmp_path):
    gold_path = _make_gold_xlsx(tmp_path / "gold.xlsx")
    proposal = MarketSchemaProposal(
        title="Корм",
        sheet="2024_ПЗ_1",
        description="Номенклатура товарів/послуг",
        hs_code="Код УКТЗЕД",
        keep=["Дата виписки", "Кількість", "Ціна"],
        fields=[
            ColumnSpec(name="ТМ", kind="brand"),
            ColumnSpec(name="Appointment", kind="values"),
            ColumnSpec(name="Type of feed", kind="values"),
            ColumnSpec(name="Вага за штуку, кг", kind="weight_kg"),
        ],
    )
    bootstrap_data = scan_gold_dataset(gold_path, proposal, min_brand_count=1)
    assert bootstrap_data.rows_scanned == 5
    assert bootstrap_data.positive_rows == 4
    assert bootstrap_data.hs_codes == ["230910"]

    # Перевірка брендів
    brand_f = next(f for f in bootstrap_data.fields if f.name == "ТМ")
    assert "Фармина" in brand_f.known
    assert "AnimAll" in brand_f.known
    assert "Farmina" in brand_f.known["Фармина"]  # витягнуто аліас із опису
    assert "Анималл" in brand_f.known["AnimAll"]  # витягнуто аліас із опису

    # Перевірка категорій
    app_f = next(f for f in bootstrap_data.fields if f.name == "Appointment")
    assert set(app_f.values) == {"Собаки", "Коти"}

    # Генерація та завантаження через load_market
    yaml_text = dump_market_yaml(bootstrap_data)
    out_yaml = tmp_path / "market.yaml"
    out_yaml.write_text(yaml_text, encoding="utf-8")

    m = load_market(out_yaml)
    assert m.title == "Корм"
    assert m.description == "Номенклатура товарів/послуг"
    assert m.hs_codes == ["230910"]
    field_names = [f.name for f in m.fields]
    assert "ТМ" in field_names
    assert "Appointment" in field_names


def test_cli_init_command(tmp_path):
    gold_path = _make_gold_xlsx(tmp_path / "gold.xlsx")
    out_yaml = tmp_path / "markets" / "feed.yaml"

    res = runner.invoke(app, [
        "init", str(gold_path),
        "-o", str(out_yaml),
    ])
    assert res.exit_code == 0, res.stdout
    assert out_yaml.exists()
    assert "Згенеровано ринок" in res.stdout
    assert "Брендів у 'ТМ'" in res.stdout

    m = load_market(out_yaml)
    assert m.description == "Номенклатура товарів/послуг"
    assert "230910" in m.hs_codes
    assert "Дата виписки" in m.keep
    assert "ТМ" not in m.keep


def test_scan_gold_dataset_with_llm_refinement(tmp_path):
    from adn.llm import MockLLM

    wb = Workbook()
    ws = wb.active
    ws.title = "2024_ПЗ_1"
    ws.append(["Номенклатура товарів/послуг", "Код УКТЗЕД", "ТМ"])
    ws.append(["Корм Farmina Vet Life Gastro 2kg", "2309101100", "Фармина"])
    ws.append(["AnimAll Snack качка 500g", "2309109000", "AnimAll"])
    gold_path = tmp_path / "gold.xlsx"
    wb.save(gold_path)

    proposal = MarketSchemaProposal(
        title="Корм",
        sheet="2024_ПЗ_1",
        description="Номенклатура товарів/послуг",
        hs_code="Код УКТЗЕД",
        keep=[],
        fields=[
            ColumnSpec(name="ТМ", kind="brand"),
        ],
    )
    # MockLLM повертає:
    # 1. Валідний бренд та суббренд, що є в описах ("Farmina", "Vet Life")
    # 2. Стоп-слово ("корм"), яке має бути відкинуто
    # 3. Галюциноване слово ("FakeBrand"), якого немає в описах, яке має бути відкинуто
    mock_llm = MockLLM(responses={
        "_default": {
            "Фармина": ["Farmina", "Vet Life", "корм", "FakeBrand"],
            "AnimAll": ["AnimAll", "Snack"],
        },
    })
    bootstrap_data = scan_gold_dataset(gold_path, proposal, min_brand_count=1, llm=mock_llm)
    brand_f = next(f for f in bootstrap_data.fields if f.name == "ТМ")
    known_farmina = brand_f.known["Фармина"]
    assert "Farmina" in known_farmina
    assert "Vet Life" in known_farmina
    assert "корм" not in known_farmina
    assert "FakeBrand" not in known_farmina

    known_animall = brand_f.known["AnimAll"]
    assert "AnimAll" in known_animall
    assert "Snack" not in known_animall


def test_multiple_brand_fields_not_mixed(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["Опис", "Код", "ТМ", "Subbrand"])
    ws.append(["Корм Farmina Vet Life Gastro 2kg", "230910", "Farmina", "Vet Life"])
    ws.append(["AnimAll Snack качка 500g", "230910", "AnimAll", "Snack"])
    p = tmp_path / "multi_brand.xlsx"
    wb.save(p)

    proposal = MarketSchemaProposal(
        title="Корм",
        sheet="Sheet1",
        description="Опис",
        hs_code="Код",
        keep=[],
        fields=[
            ColumnSpec(name="ТМ", kind="brand"),
            ColumnSpec(name="Subbrand", kind="brand"),
        ],
    )
    bootstrap_data = scan_gold_dataset(p, proposal, min_brand_count=1)
    tm_field = next(f for f in bootstrap_data.fields if f.name == "ТМ")
    sub_field = next(f for f in bootstrap_data.fields if f.name == "Subbrand")

    assert "Farmina" in tm_field.known
    assert "AnimAll" in tm_field.known
    assert "Vet Life" not in tm_field.known

    assert "Vet Life" in sub_field.known
    assert "Snack" in sub_field.known
    assert "Farmina" not in sub_field.known


def test_find_largest_sheet_and_auto_select(tmp_path):
    wb = Workbook()
    ws1 = wb.active
    ws1.title = "Лист1"
    ws1.append(["Місяць", "(Все)"])
    ws1.append([1, "Всі"])

    ws2 = wb.create_sheet("DataSheet")
    ws2.append(["Дата виписки", "Код УКТЗЕД", "Номенклатура товарів/послуг", "ТМ", "Type"])
    for i in range(10):
        ws2.append(["2024-01-01", "2309101100", f"Корм Farmina {i} кг", "Farmina", "Корм"])

    path = tmp_path / "multi_sheet.xlsx"
    wb.save(path)

    from adn.read import find_largest_sheet
    best, rows = find_largest_sheet(path)
    assert best == "DataSheet"
    assert rows >= 10

    out_yaml = tmp_path / "out.yaml"
    res = runner.invoke(app, ["init", str(path), "-o", str(out_yaml)])
    assert res.exit_code == 0, res.stdout
    assert "автоматично обрано аркуш" in res.stdout
    assert "DataSheet" in res.stdout
    m = load_market(out_yaml)
    assert m.sheet == "DataSheet"


def test_detect_dataset_mode_gold_vs_raw():
    # Gold dataset: has analyst columns with data
    gold_headers = ["Дата виписки", "Код УКТЗЕД", "Номенклатура товарів/послуг", "Кількість", "ТМ", "Type"]
    gold_sample = [
        ["2024-01-01", "230910", "Корм Farmina 10 кг", 1, "Farmina", "Сухий"],
        ["2024-01-02", "230910", "Корм AnimAll 2 кг", 2, "AnimAll", "Сухий"],
    ]
    mode, cols = detect_dataset_mode(gold_headers, gold_sample, "Номенклатура товарів/послуг", "Код УКТЗЕД")
    assert mode == "gold"
    assert set(cols) == {"ТМ", "Type"}

    # Raw dataset: only technical raw columns
    raw_headers = [
        "Дата виписки", "Код УКТЗЕД", "Номенклатура товарів/послуг",
        "Кількість", "Ціна", "Сума ПДВ", "База оподаткування",
    ]
    raw_sample = [
        ["2024-01-01", "230910", "Корм для собак 10 кг", 1, 100, 20, 100],
        ["2024-01-02", "230910", "Корм для котів 2 кг", 2, 50, 10, 50],
    ]
    mode, cols = detect_dataset_mode(raw_headers, raw_sample, "Номенклатура товарів/послуг", "Код УКТЗЕД")
    assert mode == "raw"
    assert cols == []


def test_is_customs_source():
    # Customs indicators
    assert is_customs_source(["IM_EX", "TNVED", "CCD_SD_TXT"], "CCD_SD_TXT")
    assert is_customs_source(["part", "tv", "kol1", "usd", "ukr"], "ukr")
    assert is_customs_source(["Номер декларації", "Код товару", "Опис товару"], "Опис товару")

    # VAT / Tax invoice indicators
    assert not is_customs_source(
        ["Дата виписки", "Номер ПН", "Код УКТЗЕД", "Номенклатура товарів/послуг", "Сума ПДВ"],
        "Номенклатура товарів/послуг",
    )


def test_cli_init_raw_mode_auto(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.title = "ПН_2024"
    qty = "Кількість (об’єм , обсяг)"
    price = (
        "Ціна постачання одиниці товару / послуги "
        "без урахування податку на додану вартість"
    )
    ws.append([
        "Дата виписки",
        "Місяць",
        "Рік",
        "Номер ПН",
        "Код УКТЗЕД",
        "Номенклатура товарів/послуг",
        qty,
        price,
        "Вага, кг",
        "Вартість, грн",
        "Сума ПДВ",
    ])
    for i in range(5):
        ws.append([
            f"2024-01-0{i+1}",
            1,
            2024,
            f"100{i}",
            "2309101100",
            f"Корм сухий для собак {i+1} кг",
            10,
            250,
            12,
            2500,
            500,
        ])
    raw_xlsx = tmp_path / "raw_vat.xlsx"
    wb.save(raw_xlsx)

    out_yaml = tmp_path / "raw_market.yaml"
    res = runner.invoke(app, [
        "init", str(raw_xlsx),
        "-o", str(out_yaml),
    ])
    assert res.exit_code == 0, res.stdout
    assert "Сирий файл (Raw)" in res.stdout
    assert "Податкові накладні (ПДВ / ЄРПН)" in res.stdout
    assert "split: false" in res.stdout

    m = load_market(out_yaml)
    assert not m.split
    assert m.description == "Номенклатура товарів/послуг"
    assert "230910" in m.hs_codes
    assert "Дата виписки" in m.keep
    assert qty in m.keep
    assert price in m.keep
    assert "Номер ПН" not in m.keep
    assert "Сума ПДВ" not in m.keep
    assert m.include
    assert "yaml     : читається" in res.stdout


def test_cli_init_customs_source_split_true(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Customs"
    ws.append(["DATA", "M", "Y", "IM_EX", "TNVED", "CCD_SD_TXT", "KOL1", "USD", "UKR", "PART", "NETTO"])
    for i in range(5):
        ws.append([
            "2024-01-01", 1, 2024, "ІМ40", "6806100000",
            f"Мінеральна вата у плитах {i+10} мм", 10, 1200, 48000, "A", 500,
        ])
    customs_xlsx = tmp_path / "customs.xlsx"
    wb.save(customs_xlsx)

    out_yaml = tmp_path / "customs_market.yaml"
    res = runner.invoke(app, [
        "init", str(customs_xlsx),
        "-o", str(out_yaml),
        "--raw",
    ])
    assert res.exit_code == 0, res.stdout
    assert "Митні декларації (Імпорт/Експорт)" in res.stdout
    assert "split: true" in res.stdout

    m = load_market(out_yaml)
    assert m.split
    assert m.description == "CCD_SD_TXT"
    assert "680610" in m.hs_codes
    assert m.keep == ["DATA", "M", "Y", "IM_EX", "KOL1", "USD", "UKR", "PART"]
    assert "NETTO" not in m.keep
    assert "TNVED" not in m.keep


def test_cli_init_conflicting_flags(tmp_path):
    raw_xlsx = tmp_path / "dummy.xlsx"
    wb = Workbook()
    wb.save(raw_xlsx)
    out_yaml = tmp_path / "dummy.yaml"

    res = runner.invoke(app, [
        "init", str(raw_xlsx),
        "-o", str(out_yaml),
        "--raw",
        "--gold",
    ])
    assert res.exit_code != 0
    assert "не можна одночасно вказувати --raw та --gold" in res.stdout


def test_guess_description_prefers_customs_full_text():
    headers = ["IM_EX", "TNVED", "NAME_PRIM", "CCD_SD_TXT", "USD"]
    sample = [["ІМ40", "680610", "вата", "мінеральна вата у плитах 50 мм", 10]]
    assert guess_description(headers, sample) == "CCD_SD_TXT"


def test_select_keep_drops_counterparty_columns():
    short, omitted = select_keep_columns([
        "Дата виписки", "Номер ПН", "Сума ПДВ", "Кількість",
        "ІПН (Продавець)", "Вага, кг",
    ])
    assert short == ["Дата виписки", "Кількість", "Вага, кг"]
    assert "Номер ПН" in omitted
    assert "ІПН (Продавець)" in omitted


def test_select_hs_prefixes_requires_dominant():
    mixed = Counter({"300490": 40, "330790": 35, "230910": 25})
    codes, warn = select_hs_prefixes(mixed)
    assert codes == []
    assert warn and "неоднорідні" in warn

    dominant = Counter({"230910": 80, "330790": 20})
    codes, warn = select_hs_prefixes(dominant)
    assert codes[0] == "230910"
    assert warn is None


def test_draft_include_from_descriptions():
    title, include = draft_title_and_include([
        "Корм сухий для собак Farmina 10 кг",
        "Корм сухий для собак AnimAll 2 кг",
        "Корм вологий для котів 0.1 кг",
    ])
    assert "корм" in include
    assert title.lower().startswith("корм") or "корм" in include


def test_is_monitoring_source():
    assert is_monitoring_source(["KD", "HS Code", "Product name", "Date", "Note"])
    assert not is_monitoring_source([
        "Дата виписки", "Код УКТЗЕД", "Номенклатура товарів/послуг", "Сума ПДВ",
    ])
    assert not is_monitoring_source(["IM_EX", "TNVED", "CCD_SD_TXT"])


def test_heuristic_schema_proposal_detects_section():
    headers = [
        "Номенклатура товарів/послуг",
        "Код УКТЗЕД",
        "Type",
        "Shape",
        "Length, m",
        "d1, m",
        "d2, m",
        "d3, m",
        "Thickness, m",
    ]
    sample = [
        [
            "U-профіль 1,5 мм т(32х200х32 3,000м.)",
            "721691",
            "Профіль",
            "U",
            3.0,
            0.2,
            0.032,
            0.032,
            0.0015,
        ],
        [
            "Z-профіль 2,0 мм т(35х76х35 2,000м.)",
            "721691",
            "Профіль",
            "Z",
            2.0,
            0.076,
            0.035,
            0.035,
            0.002,
        ],
    ]
    proposal = propose_schema_with_llm(headers, sample, "sheet1", llm=None)
    assert len(proposal.fields) == 1
    sec = proposal.fields[0]
    assert sec.name == "section"
    assert sec.kind == "section"
    assert sec.extra.get("type_column") == "Type"
    assert sec.extra.get("shape_column") == "Shape"
    assert sec.extra.get("dims") == ["d1, m", "d2, m", "d3, m"]
    assert "d1, m" not in [f.name for f in proposal.fields if f.kind == "length_m"]


def test_heuristic_raw_fields_detects_section(tmp_path):
    from adn.init_market import _heuristic_raw_fields

    descs = [
        "U-профіль 1,5 мм т(32х200х32 3,000м.)",
        "U-профіль 2,0 мм т(32х104х32 3,000м.)",
        "Z-профіль 2,0 мм т(35х76х35 2,000м.)",
        "С-профіль 1,5 мм(32х150х32 3,000м.)",
        "Омега-профіль 1,00 мм т(20х20х40х20х20 3,000м.)",
    ]
    _title, _include, fields = _heuristic_raw_fields(descs)
    kinds = [f.kind for f in fields]
    assert "section" in kinds
    sec_field = next(f for f in fields if f.kind == "section")
    assert "U" in sec_field.extra.get("shapes", {})
    assert "d1, m" in sec_field.extra.get("dims", [])


def test_dump_and_load_section_market_yaml(tmp_path):
    from adn.init_market import (
        InitializedField,
        MarketBootstrapData,
        dump_market_yaml,
    )

    data = MarketBootstrapData(
        proposal=MarketSchemaProposal(
            title="Гнутий профіль",
            sheet="data",
            description="Опис",
            hs_code="Код",
            keep=["Дата", "Кількість"],
            fields=[ColumnSpec(name="section", kind="section")],
        ),
        hs_codes=["721691"],
        fields=[
            InitializedField(
                name="section",
                kind="section",
                extra={
                    "type_column": "Type",
                    "type_value": "Профіль",
                    "shape_column": "Shape",
                    "shapes": {
                        "U": "(?i)^u[\\s-]*проф",
                        "Z": "(?i)^z[\\s-]*проф",
                    },
                    "thickness_column": "Thickness, m",
                    "length_column": "Length, m",
                    "dims": ["d1, m", "d2, m", "d3, m"],
                },
            )
        ],
        rows_scanned=10,
        positive_rows=10,
    )
    yaml_text = dump_market_yaml(data)
    out_file = tmp_path / "test_sec.yaml"
    out_file.write_text(yaml_text, encoding="utf-8")

    market = load_market(out_file)
    assert market.title == "Гнутий профіль"
    sec_f = next(f for f in market.fields if f.kind == "section")
    assert sec_f.output_columns() == [
        "Type", "Shape", "Thickness, m", "Length, m", "d1, m", "d2, m", "d3, m"
    ]


def test_resolve_raw_market_scope_offline():
    from adn.init_market import resolve_raw_market_scope

    descs = [
        "Z-профіль 32х100х32 1.5мм L=3.000м",
        "U-профіль 32х150х32 2.0мм L=3.000м",
        "Сендвіч-панель стінова 100мм",
    ]
    # 1. With scope prompt
    title, inc, exc = resolve_raw_market_scope(descs, scope_prompt="профіль")
    assert title == "Профіль"
    assert "профіль" in inc
    assert "Z" in inc and "U" in inc
    assert exc == ""

    # 2. With include override
    title, inc, exc = resolve_raw_market_scope(
        descs,
        include_override="профіль.*оцинкований",
        exclude_override="послуг|пакет",
    )
    assert inc == "профіль.*оцинкований"
    assert exc == "послуг|пакет"


def test_scope_prompt_uses_observed_word_after_shape():
    from adn.init_market import resolve_raw_market_scope

    descs = [
        "U-профіль 1,5 мм т(32х200х32 3,000м.)",
        "Z-профіль 2,0 мм т(35х76х35 2,000м.)",
        "Омега-профіль 1,00 мм т(20х20х40х20х20 3,000м.)",
        "С-профіль 1,5 мм(32х150х32 3,000м.)",
        "Сендвіч-панель стінова 100мм",
    ]
    _title, inc, _exc = resolve_raw_market_scope(descs, scope_prompt="гнутий профіль")
    rx = re.compile(inc, re.I)
    assert rx.search(descs[0])
    assert rx.search(descs[2])
    assert not rx.search(descs[-1])
    assert not re.search(r"-\\s\*гнутий", inc)

    _title, inc_rev, _exc = resolve_raw_market_scope(descs, scope_prompt="профіль гнутий")
    assert re.compile(inc_rev, re.I).search(descs[0])
    assert not re.search(r"-\\s\*гнутий", inc_rev)

    with_extra = descs + ["гнутий елемент без форми 3м", "Металопрофіль ТП 20 СО"]
    _title, inc_or, _exc = resolve_raw_market_scope(with_extra, scope_prompt="гнутий профіль")
    rx_or = re.compile(inc_or, re.I)
    assert rx_or.search(descs[0])
    # Структурний шаблон форми не повинен матчити безформні елементи чи профнастил,
    # щоб у результатах нормалізації не виникало рядків із порожніми section-полями
    assert not rx_or.search("гнутий елемент без форми 3м")
    assert not rx_or.search("Металопрофіль ТП 20 СО")
    assert not rx_or.search(descs[-1])
    assert not re.search(r"-\\s\*гнутий", inc_or)


def test_scope_llm_include_falls_back_when_it_matches_nothing():
    from adn.init_market import resolve_raw_market_scope
    from adn.llm import MockLLM

    descs = [
        "U-профіль 1,5 мм т(32х200х32 3,000м.)",
        "Z-профіль 2,0 мм т(35х76х35 2,000м.)",
    ]
    llm = MockLLM(responses={
        "межу ринку": {
            "title": "Гнутий профіль",
            "include": r"(?:U|Z)\s*-\s*гнутий|гнутий",
            "exclude": "",
        },
    })
    _title, inc, _exc = resolve_raw_market_scope(descs, scope_prompt="гнутий профіль", llm=llm)
    assert re.compile(inc, re.I).search(descs[0])
    assert not re.search(r"-\\s\*гнутий", inc)


def test_detect_composite_raw_field_threshold():
    from adn.init_market import _detect_composite_raw_field

    # 9 rows of section in 100 total rows (9% < 15%, but count >= 8)
    descs = [
        "Z-профіль 32х100х32 1.5мм L=3.000м",
        "U-профіль 32х150х32 2.0мм L=3.000м",
        "С-профіль 32х120х32 1.5мм L=3.000м",
        "Z-профіль 35х80х35 2.0мм L=4.000м",
        "Омега-профіль 20х20х40х20 1.0мм L=3.000м",
        "U-профіль 40х160х40 2.0мм L=3.000м",
        "Z-профіль 32х100х32 1.5мм L=3.000м",
        "С-профіль 32х150х32 2.0мм L=3.000м",
        "U-профіль 32х104х32 3.0мм L=3.000м",
    ] + ["Інший супутній виріб загального призначення"] * 91

    field = _detect_composite_raw_field(descs)
    assert field is not None
    assert field.kind == "section"
    assert "U" in field.extra["shapes"]
    assert "Z" in field.extra["shapes"]
    assert field.extra["type_value"] == "Профіль"


def test_bootstrap_raw_dataset_with_scope_prompt(tmp_path):
    from adn.init_market import bootstrap_raw_dataset

    wb = Workbook()
    ws = wb.active
    ws.title = "data"
    ws.append(["Номенклатура", "УКТЗЕД", "Сума"])
    # 20 rows of dominant product with HS code 730890
    for _ in range(20):
        ws.append(["Сендвіч-панель стінова PIR 100мм", "7308900000", 1000])
    # 9 rows of target profile with HS code 721691
    for _ in range(9):
        ws.append(["Z-профіль 32х100х32 1.5мм L=3.000м", "7216910000", 300])

    fpath = tmp_path / "factory_raw.xlsx"
    wb.save(fpath)

    # Scoped run with --prompt "профіль"
    b_data = bootstrap_raw_dataset(
        path=fpath,
        sheet="data",
        description="Номенклатура",
        hs_code="УКТЗЕД",
        keep=["Сума"],
        sample_descriptions=[],
        scope_prompt="профіль",
    )

    assert b_data.proposal.title == "Профіль"
    assert "профіль" in b_data.include.lower()
    # HS code must be 721691 (from the scoped rows, not 730890 from sandwich panels)
    assert b_data.hs_codes == ["721691"]
    # Section field must be detected
    kinds = [f.kind for f in b_data.fields]
    assert "section" in kinds


def test_bootstrap_raw_dataset_scope_excludes_sheet_profiles_and_prevents_empty_sections(tmp_path):
    from adn.init_market import bootstrap_raw_dataset
    from adn.measures import section_fields

    wb = Workbook()
    ws = wb.active
    ws.title = "data"
    ws.append(["Номенклатура", "УКТЗЕД", "Сума"])

    # Real profiles with geometry (U, Z, C, Омега)
    for shape in ["U", "Z", "С", "Омега"]:
        ws.append([f"{shape}-профіль 1,5 мм т(32х200х32 3,000м.)", "7216910000", 300])

    # Sheet profiles (metal sheeting) under same HS code but without section shapes
    for i in range(10):
        ws.append([f"Металопрофіль ТП {i} СО поліестер 0,7 мм(5,250м.)", "7216910000", 200])

    # Other non-target items
    ws.append(["Сендвіч-панель стінова 100мм", "7308900000", 500])

    fpath = tmp_path / "mixed_raw.xlsx"
    wb.save(fpath)

    b_data = bootstrap_raw_dataset(
        path=fpath,
        sheet="data",
        description="Номенклатура",
        hs_code="УКТЗЕД",
        keep=["Сума"],
        sample_descriptions=[],
        scope_prompt="гнутий сталевий профіль",
    )

    # Include pattern must only match structural profiles, not sheeting
    rx = re.compile(b_data.include, re.I)
    assert rx.search("U-профіль 1,5 мм т(32х200х32 3,000м.)")
    assert rx.search("Z-профіль 2,0 мм т(35х76х35 2,000м.)")
    assert rx.search("С-профіль 1,5 мм(32х150х32 3,000м.)")
    assert not rx.search("Металопрофіль ТП 20 СО поліестер 0,7 мм")
    assert not rx.search("Сендвіч-панель стінова 100мм")

    # Every item matching include must parse section fields successfully without being empty
    sec_field = next(f for f in b_data.fields if f.kind == "section")
    for shape in ["U", "Z", "С", "Омега"]:
        res = section_fields(f"{shape}-профіль 1,5 мм т(32х200х32 3,000м.)", sec_field.extra)
        assert res.get("Shape")
        assert res.get("Thickness, m") == 0.0015
        assert res.get("Length, m") == 3.0


def test_brand_stop_words_collection_is_market_agnostic():
    from adn.init_market import InitializedField, _collect_brand_stop_words

    fields = [
        InitializedField(name="Category", kind="values", values=["Сегмент А", "Сегмент Б"]),
        InitializedField(
            name="section",
            kind="section",
            extra={"shapes": {"Z": "z", "U": "u"}, "type_value": "Балка"},
        ),
        InitializedField(
            name="ТМ",
            kind="brand",
            extra={"stop_words": ["кастомне_стопслово"]},
        ),
    ]

    stops = _collect_brand_stop_words(
        title="Будівельні конструкції",
        fields=fields,
        exclude="непотріб|брак",
        extra_stops=["додаткове"],
    )

    # Dynamic market title
    assert "будівельні" in stops
    assert "конструкції" in stops
    # Exclude pattern
    assert "непотріб" in stops
    assert "брак" in stops
    # Categories and section shapes/types
    assert "сегмент" in stops
    assert "балка" in stops
    assert "z" in stops
    assert "u" in stops
    # Custom stop words from YAML extra
    assert "кастомне_стопслово" in stops
    assert "додаткове" in stops
    # Generic commercial stops
    assert "товар" in stops
    assert "упаковка" in stops


def test_dump_and_load_brand_stop_words(tmp_path):
    from adn.init_market import (
        InitializedField,
        MarketBootstrapData,
        dump_market_yaml,
    )

    data = MarketBootstrapData(
        proposal=MarketSchemaProposal(
            title="Тестовий ринок",
            sheet="data",
            description="Опис",
            hs_code="Код",
            keep=["Кількість"],
            fields=[ColumnSpec(name="ТМ", kind="brand")],
        ),
        hs_codes=["123456"],
        fields=[
            InitializedField(
                name="ТМ",
                kind="brand",
                known={"BrandX": ["BrandX", "AliasX"]},
                extra={"stop_words": ["деталь", "аксесуар"]},
            )
        ],
        rows_scanned=10,
        positive_rows=10,
    )
    yaml_text = dump_market_yaml(data)
    out_file = tmp_path / "test_brand_stops.yaml"
    out_file.write_text(yaml_text, encoding="utf-8")

    market = load_market(out_file)
    brand_f = next(f for f in market.fields if f.name == "ТМ")
    assert brand_f.kind == "brand"
    assert brand_f.known == {"BrandX": ["BrandX", "AliasX"]}
    assert brand_f.extra.get("stop_words") == ["деталь", "аксесуар"]







def test_learn_include_from_labels_prefers_discriminative_words():
    from adn.init_market import learn_include_from_labels

    labeled = Counter({
        "zorvex alpha 10 kg": 40,
        "zorvex beta 5 kg": 30,
        "kelmar gamma 2 kg": 25,
        "kelmar delta 1 kg": 5,
    })
    unlabeled = Counter({
        "common service fee": 50,
        "common packaging box": 60,
        "zorvex alpha 10 kg": 1,
    })
    include, warning = learn_include_from_labels(labeled, unlabeled)
    rx = re.compile(include, re.I)
    assert "zorvex" in include and "kelmar" in include
    assert "common" not in include
    assert rx.search("zorvex beta 5 kg") and rx.search("kelmar delta 1 kg")
    assert not rx.search("common service fee")
    assert warning is None


def test_learn_include_from_labels_without_discriminative_words():
    from adn.init_market import learn_include_from_labels

    both = Counter({"shared token alpha": 10, "shared token beta": 10})
    include, warning = learn_include_from_labels(both, both)
    assert include == ""
    assert warning and "--prompt" in warning


def test_scan_gold_dataset_learns_include_from_labeled_rows(tmp_path):
    gold_path = _make_gold_xlsx(tmp_path / "gold.xlsx")
    proposal = MarketSchemaProposal(
        title="Ринок",
        sheet="2024_ПЗ_1",
        description="Номенклатура товарів/послуг",
        hs_code="Код УКТЗЕД",
        keep=["Дата виписки"],
        fields=[
            ColumnSpec(name="ТМ", kind="brand"),
            ColumnSpec(name="Appointment", kind="values"),
        ],
    )
    data = scan_gold_dataset(gold_path, proposal, min_brand_count=1)
    assert data.include
    rx = re.compile(data.include, re.I)
    assert rx.search("Корм для собак Farmina 10 кг")
    assert not rx.search("Борошно пшеничне")

    out = tmp_path / "market.yaml"
    out.write_text(dump_market_yaml(data), encoding="utf-8")
    market = load_market(out)
    assert market.include == data.include


def test_scan_gold_dataset_scope_overrides(tmp_path):
    gold_path = _make_gold_xlsx(tmp_path / "gold.xlsx")
    proposal = MarketSchemaProposal(
        title="Ринок",
        sheet="2024_ПЗ_1",
        description="Номенклатура товарів/послуг",
        hs_code="Код УКТЗЕД",
        keep=[],
        fields=[ColumnSpec(name="ТМ", kind="brand")],
    )
    forced = scan_gold_dataset(
        gold_path, proposal, min_brand_count=1,
        include_override="animall|анималл", exclude_override="ласощ",
    )
    assert forced.include == "animall|анималл"
    assert forced.exclude == "ласощ"

    focused = scan_gold_dataset(gold_path, proposal, min_brand_count=1, scope_prompt="farmina")
    assert re.compile(focused.include, re.I).search("Корм для собак Farmina 10 кг")
    assert not re.compile(focused.include, re.I).search("AnimAll консерви")

    only_exclude = scan_gold_dataset(
        gold_path, proposal, min_brand_count=1, exclude_override="ласощ"
    )
    assert only_exclude.exclude == "ласощ"
    assert only_exclude.include


def test_cli_init_gold_prints_include_and_scope_hint(tmp_path):
    gold_path = _make_gold_xlsx(tmp_path / "gold.xlsx")
    out_yaml = tmp_path / "markets" / "learned.yaml"
    res = runner.invoke(app, ["init", str(gold_path), "-o", str(out_yaml)])
    assert res.exit_code == 0, res.stdout
    assert "Рекомендований include" in res.stdout
    assert "--prompt" in res.stdout  # підказка, коли діалог недоступний
    assert load_market(out_yaml).include

    forced_yaml = tmp_path / "markets" / "forced.yaml"
    res = runner.invoke(app, [
        "init", str(gold_path), "-o", str(forced_yaml), "--include", "farmina", "--exclude", "ласощ",
    ])
    assert res.exit_code == 0, res.stdout
    market = load_market(forced_yaml)
    assert market.include == "farmina"
    assert market.exclude == "ласощ"


def test_cli_init_asks_scope_focus_in_gold_and_raw(tmp_path, monkeypatch):
    import adn.cli as cli_mod

    monkeypatch.setattr(cli_mod, "_is_interactive", lambda: True)

    gold_path = _make_gold_xlsx(tmp_path / "gold.xlsx")
    gold_yaml = tmp_path / "markets" / "gold_focus.yaml"
    res = runner.invoke(app, ["init", str(gold_path), "-o", str(gold_yaml)], input="farmina\n")
    assert res.exit_code == 0, res.stdout
    assert "Фокус ринку" in res.stdout
    inc = load_market(gold_yaml).include
    assert re.compile(inc, re.I).search("Корм для собак Farmina 10 кг")
    assert not re.compile(inc, re.I).search("AnimAll консерви")

    wb = Workbook()
    ws = wb.active
    ws.title = "data"
    ws.append(["Номенклатура товарів/послуг", "Код УКТЗЕД"])
    for _ in range(6):
        ws.append(["Z-профіль 32х100х32 1.5мм L=3.000м", "7216910000"])
    for _ in range(6):
        ws.append(["Сендвіч-панель стінова 100мм", "7308900000"])
    raw_path = tmp_path / "raw.xlsx"
    wb.save(raw_path)
    raw_yaml = tmp_path / "markets" / "raw_focus.yaml"
    res = runner.invoke(app, ["init", str(raw_path), "-o", str(raw_yaml), "--raw"], input="профіль\n")
    assert res.exit_code == 0, res.stdout
    assert "Фокус ринку" in res.stdout
    market = load_market(raw_yaml)
    assert re.compile(market.include, re.I).search("Z-профіль 32х100х32 1.5мм L=3.000м")
    assert not re.compile(market.include, re.I).search("Сендвіч-панель стінова 100мм")
    assert market.hs_codes == ["721691"]

    # Enter без тексту — діалог не блокує, межа визначається автоматично
    skip_yaml = tmp_path / "markets" / "skip.yaml"
    res = runner.invoke(app, ["init", str(gold_path), "-o", str(skip_yaml)], input="\n")
    assert res.exit_code == 0, res.stdout
    assert load_market(skip_yaml).include


def _make_scope_xlsx(path: Path) -> Path:
    """Цільові рядки розмічені повністю, «решта» — лише бренд. Слова вигадані."""
    wb = Workbook()
    ws = wb.active
    ws.title = "data"
    ws.append(["Номенклатура", "Код УКТЗЕД", "ТМ", "Тип", "Призначення"])
    kinds = {"Рекс": "rexor", "Мяу": "mewtra", "Птах": "birdix"}
    for label, word in kinds.items():
        for i in range(60):
            ws.append([f"Продукт {word} Nova{i % 5} {100 + i} г", "230910", "Нова", "Основний", label])
    for i in range(40):
        ws.append([f"Супутній zorplex сервіс {i}", "230910", "Нова", None, None])
    wb.save(path)
    return path


def _scope_proposal() -> MarketSchemaProposal:
    return MarketSchemaProposal(
        title="Ринок",
        sheet="data",
        description="Номенклатура",
        hs_code="Код УКТЗЕД",
        keep=[],
        fields=[
            ColumnSpec(name="ТМ", kind="brand"),
            ColumnSpec(name="Тип", kind="values"),
            ColumnSpec(name="Призначення", kind="values"),
        ],
    )


def test_gold_include_uses_fully_labeled_rows_and_value_words(tmp_path):
    path = _make_scope_xlsx(tmp_path / "scope.xlsx")
    data = scan_gold_dataset(path, _scope_proposal(), min_brand_count=1)
    rx = re.compile(data.include, re.I)
    assert rx.search("Продукт rexor Nova1 100 г")
    assert rx.search("Продукт mewtra Nova2 120 г")
    assert not rx.search("Супутній zorplex сервіс 3")
    assert "Призначення" in data.include_note
    assert "нова" not in data.include.lower()  # бренд не потрапляє в межу


def test_include_from_value_keywords_prefers_field_with_best_recall():
    from adn.init_market import InitializedField, include_from_value_keywords

    labeled = Counter({"alpha one": 10, "beta two": 10, "gamma three": 10})
    rest = Counter({"other thing": 10})
    broad = InitializedField(name="Audience", kind="values", keywords={"a": "alpha", "b": "beta|gamma"})
    narrow = InitializedField(name="Form", kind="values", keywords={"x": "one"})
    res = include_from_value_keywords([narrow, broad], labeled, rest)
    assert res == ("alpha|beta|gamma", "Audience")
    assert include_from_value_keywords([narrow], labeled, rest) is None  # recall 33% < 90%


class _StemLLM:
    name = "stub"

    def __init__(self, stems):
        self.stems = stems
        self.prompts: list[str] = []

    def generate_json(self, prompt):
        self.prompts.append(prompt)
        return {"stems": self.stems}


def test_refine_include_with_llm_keeps_only_data_verified_stems():
    from adn.init_market import InitializedField, refine_include_with_llm

    labeled = Counter({
        "rexor food 1 kg": 50,
        "rexorik snack": 30,
        "mewtra food 2 kg": 40,
        "mewtrix snack": 30,
    })
    rest = Counter({"service fee": 10})
    field = InitializedField(name="Audience", kind="values", values=["Рекс", "Мяу"])
    llm = _StemLLM(["rexor", "mewtr", "invented", "(broken", "a|b", "service"])
    inc, warn = refine_include_with_llm(llm, field, r"\brexor|\bmewtra", labeled, rest)
    assert inc == "rexor|mewtr"  # вигадане, зламане, складене й нецільове відкинуто
    assert warn is None
    missed_block = llm.prompts[0].split("Приклади цільових описів")[0]
    assert "mewtrix snack" in missed_block  # непокритий поточною межею опис показано моделі
    assert "rexor food" not in missed_block


def test_refine_include_with_llm_falls_back_when_nothing_verified():
    from adn.init_market import InitializedField, refine_include_with_llm

    labeled = Counter({"rexor food": 10})
    field = InitializedField(name="Audience", kind="values", values=["Рекс"])
    inc, warn = refine_include_with_llm(_StemLLM(["nothing"]), field, "rexor", labeled, Counter())
    assert inc == "rexor"
    assert warn and "лишено" in warn


def test_scan_gold_dataset_with_llm_extends_include(tmp_path):
    path = _make_scope_xlsx(tmp_path / "scope.xlsx")
    llm = _StemLLM(["rexo", "mewtr", "birdi", "ghost"])
    data = scan_gold_dataset(path, _scope_proposal(), min_brand_count=1, llm=llm)
    assert "ghost" not in data.include
    assert "розширені LLM" in data.include_note
    assert re.compile(data.include, re.I).search("Продукт birdix Nova1 100 г")


def test_vertex_json_records_last_error(monkeypatch):
    import requests

    from adn.init_market import _vertex_json

    class _Resp:
        status_code = 403
        text = "denied"

        def json(self):
            return {"error": {"message": "Permission denied\nsecond line"}}

    class _Llm:
        endpoint = "https://x"
        project = "p"
        location = "l"
        model = "m"
        timeout = 1

        def _token(self):
            return "t"

    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp())
    llm = _Llm()
    assert _vertex_json(llm, "q") is None
    assert llm.last_error == "HTTP 403: Permission denied"


def test_is_overfitted_include():
    from adn.init_market import _is_overfitted_include

    # Overfitted regexes with dimensions/numbers
    assert _is_overfitted_include(r"[UZ]-профіль \d+,\d+ мм т\(\d+х\d+х\d+ \d+,\d+м\.\)")
    assert _is_overfitted_include(r"профіль \d+х\d+")
    assert _is_overfitted_include(r"лист \d+,\d+ мм")
    assert _is_overfitted_include(r"балка \d+м")

    # Valid categorical includes
    assert not _is_overfitted_include(r"(?:C|U|Z|Омега|С)\s*[-–—]\s*профіль")
    assert not _is_overfitted_include(r"корм|farmina")
    assert not _is_overfitted_include(r"сендвіч|панель")
    assert not _is_overfitted_include("")


def test_clean_duplicate_section_fields():
    from adn.init_market import InitializedField, _clean_duplicate_section_fields

    comp = InitializedField(
        name="section",
        kind="section",
        extra={
            "type_column": "Type",
            "type_value": "Профіль",
            "shape_column": "Shape",
            "shapes": {"U": "u", "Z": "z", "Омега": "омега", "С": "с"},
            "thickness_column": "Thickness, m",
            "length_column": "Length, m",
            "dims": ["d1, m", "d2, m", "d3, m", "d4, m", "d5, m"],
        },
    )

    fields = [
        InitializedField(name="Тип профілю", kind="values", values=["Z-профіль", "U-профіль"]),
        InitializedField(name="Розміри перерізу", kind="section", extra={"shapes": {"U": "u", "Z": "z"}}),
        InitializedField(name="Довжина", kind="length_m"),
        InitializedField(name="Товщина виробу", kind="thickness_mm"),
        InitializedField(name="ТМ", kind="brand"),
        InitializedField(name="Покриття", kind="values", values=["Оцинкований", "Поліестер"]),
    ]

    cleaned = _clean_duplicate_section_fields(fields, comp)
    names = [f.name for f in cleaned]
    assert "Тип профілю" not in names
    assert "Розміри перерізу" not in names
    assert "Довжина" not in names
    assert "Товщина виробу" not in names

    assert "ТМ" in names
    assert "Покриття" in names
    assert "section" in names

    sec = next(f for f in cleaned if f.name == "section")
    assert len(sec.extra["shapes"]) == 4
    assert len(sec.extra["dims"]) == 5

