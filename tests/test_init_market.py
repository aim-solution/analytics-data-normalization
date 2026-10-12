"""Тести для команди ініціалізації ринку з еталону (adn init)."""
from pathlib import Path

from openpyxl import Workbook
from typer.testing import CliRunner

from adn.cli import app
from adn.init_market import (
    ColumnSpec,
    MarketSchemaProposal,
    dump_market_yaml,
    propose_schema_with_llm,
    scan_gold_dataset,
)
from adn.market import load_market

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
        "ТМ", "Appointment", "Вага за штуку, кг",
    ]
    sample = [["2024-01-01", "230910", "Корм Farmina 10 кг", "Фармина", "Собаки", 10.0]]
    proposal = propose_schema_with_llm(headers, sample, "sheet1", llm=None)
    assert proposal.description == "Номенклатура товарів/послуг"
    assert proposal.hs_code == "Код УКТЗЕД"
    assert "Дата виписки" in proposal.keep

    kinds = {f.name: f.kind for f in proposal.fields}
    assert kinds.get("ТМ") == "brand"
    assert kinds.get("Appointment") == "values"
    assert kinds.get("Вага за штуку, кг") == "weight_kg"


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
        "--no-llm",
    ])
    assert res.exit_code == 0, res.stdout
    assert out_yaml.exists()
    assert "Згенеровано ринок" in res.stdout
    assert "Брендів у 'ТМ'" in res.stdout

    m = load_market(out_yaml)
    assert m.description == "Номенклатура товарів/послуг"
    assert "230910" in m.hs_codes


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
    res = runner.invoke(app, ["init", str(path), "-o", str(out_yaml), "--no-llm"])
    assert res.exit_code == 0, res.stdout
    assert "автоматично обрано аркуш" in res.stdout
    assert "DataSheet" in res.stdout
    m = load_market(out_yaml)
    assert m.sheet == "DataSheet"

