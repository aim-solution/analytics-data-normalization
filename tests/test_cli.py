from typer.testing import CliRunner

from adn.cli import app

runner = CliRunner()


def test_help_shows_parse():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "parse" in result.stdout


def test_parse_help():
    result = runner.invoke(app, ["parse", "--help"])
    assert result.exit_code == 0
    assert "--market" in result.stdout
    assert "--clusters" in result.stdout
    assert "--no-llm" in result.stdout
    assert "--sync-yaml" in result.stdout


def test_parse_offline(tiny_market, pet_xlsx, tmp_path):
    out = tmp_path / "out.xlsx"
    result = runner.invoke(app, [
        "parse", str(pet_xlsx),
        "--market", str(tiny_market),
        "--no-llm",
        "--output", str(out),
    ])
    assert result.exit_code == 0, result.stdout
    assert out.exists()
    assert "кластерів" in result.stdout


def test_sync_yaml_requires_fixes(pet_xlsx, tiny_market, tmp_path):
    result = runner.invoke(app, [
        "parse", str(pet_xlsx),
        "--market", str(tiny_market),
        "--no-llm",
        "--sync-yaml",
        "--output", str(tmp_path / "out.xlsx"),
    ])
    assert result.exit_code == 2
    assert "--fixes" in result.stdout


def test_parse_sync_yaml_adds_brand(pet_xlsx, tiny_market, tmp_path):
    from openpyxl import Workbook

    prev = tmp_path / "prev.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "unique"
    ws.append(["Представник", "ТМ", "_cluster"])
    ws.append(["Whiskas пауч для котів", "Whiskas", "cl-new"])
    wb.save(prev)
    out = tmp_path / "out.xlsx"
    result = runner.invoke(app, [
        "parse", str(pet_xlsx),
        "--market", str(tiny_market),
        "--no-llm",
        "--fixes", str(prev),
        "--sync-yaml",
        "--output", str(out),
    ])
    assert result.exit_code == 0, result.stdout
    text = tiny_market.read_text(encoding="utf-8")
    assert "Whiskas: [Whiskas]" in text
    assert "yaml" in result.stdout
    assert "Whiskas" in result.stdout


def test_draft_when_market_missing(pet_xlsx, tmp_path):
    dest = tmp_path / "new-market.yaml"
    result = runner.invoke(app, [
        "parse", str(pet_xlsx),
        "--market", str(dest),
    ])
    assert result.exit_code == 0, result.stdout
    assert dest.exists()
    text = dest.read_text(encoding="utf-8")
    assert "Номенклатура" in text
    assert "fields:" in text
