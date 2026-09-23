from typer.testing import CliRunner

from adn.cli import app

runner = CliRunner()


def test_root_help_ukrainian_scenarios():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "звичайний місяць" in result.stdout
    assert "новий ринок" in result.stdout
    assert "словник з еталону" in result.stdout


def test_run_help():
    result = runner.invoke(app, ["run", "--help"])
    assert result.exit_code == 0
    assert "офлайн" in result.stdout.lower() or "Без мережі" in result.stdout


def test_llm_check_none():
    result = runner.invoke(app, ["llm", "check", "--provider", "none"])
    assert result.exit_code == 0
    assert "мережевих викликів немає" in result.stdout or "OK" in result.stdout


def test_doctor_no_token():
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code in (0, 1)
    assert "token" not in result.stdout.lower()
    assert "ya29" not in result.stdout
    assert "BEGIN" not in result.stdout


def test_run_rejects_gold_file(tmp_path, pilot):
    import openpyxl
    xlsx = tmp_path / "gold.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["KD", "Product name", "Subbrand", "Date"])
    ws.append([1, "IZOVAT 100-100", "IZOVAT 100", "2024-12-01"])
    wb.save(xlsx)
    result = runner.invoke(
        app, ["run", "--input", str(xlsx), "--project", str(pilot), "--yes"])
    text = (result.stdout or "") + (result.stderr or "")
    assert result.exit_code != 0
    assert "еталон" in text.lower() or "еталон" in str(result.exception)
