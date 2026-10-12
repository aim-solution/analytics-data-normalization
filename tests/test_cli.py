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
