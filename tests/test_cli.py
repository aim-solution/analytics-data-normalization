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


def test_open_help():
    result = runner.invoke(app, ["open", "--help"])
    assert result.exit_code == 0
    assert "--path" in result.stdout
    assert "--final" in result.stdout


def test_open_resolves_path_without_launching(monkeypatch, tmp_path):
    from adn import ctx

    monkeypatch.setattr(ctx, "ROOT", tmp_path)
    proj = tmp_path / "projects" / "demo"
    proj.mkdir(parents=True)
    out = tmp_path / "data" / "output" / "demo"
    out.mkdir(parents=True)
    run = out / "file__run_2026-09-30_1200.xlsx"
    run.write_bytes(b"run")
    (out / "LATEST.txt").write_text(f"{run.name}\n{run.resolve()}\n", encoding="utf-8")

    launched = []

    def fake_run(cmd, check=False):
        launched.append(cmd)
        return None

    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("subprocess.run", fake_run)
    result = runner.invoke(app, ["open", "--project", str(proj)])
    assert result.exit_code == 0
    printed = "".join((result.stdout or "").split())
    assert str(run.resolve()) in printed
    assert launched and launched[0][0] == "open"
    assert launched[0][1] == str(run)


def test_open_final_uses_delivery_pointer(monkeypatch, tmp_path):
    from adn import ctx

    monkeypatch.setattr(ctx, "ROOT", tmp_path)
    proj = tmp_path / "projects" / "demo"
    proj.mkdir(parents=True)
    out = tmp_path / "data" / "output" / "demo"
    out.mkdir(parents=True)
    working = out / "file__run_2026-09-30_1300.xlsx"
    delivery = out / "file__run_2026-09-30_1200.xlsx"
    working.write_bytes(b"work")
    delivery.write_bytes(b"full")
    (out / "LATEST.txt").write_text(f"{working.name}\n{working.resolve()}\n", encoding="utf-8")
    (out / "FINAL.txt").write_text(f"{delivery.name}\n{delivery.resolve()}\n", encoding="utf-8")

    launched = []
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("subprocess.run", lambda cmd, check=False: launched.append(cmd))
    result = runner.invoke(app, ["open", "--project", str(proj), "--final"])
    assert result.exit_code == 0
    assert launched[0][1] == str(delivery)


def test_open_missing_exits(monkeypatch, tmp_path):
    from adn import ctx

    monkeypatch.setattr(ctx, "ROOT", tmp_path)
    proj = tmp_path / "projects" / "demo"
    proj.mkdir(parents=True)
    (tmp_path / "data" / "output" / "demo").mkdir(parents=True)
    result = runner.invoke(app, ["open", "--project", str(proj)])
    assert result.exit_code != 0
    text = (result.stdout or "") + (result.stderr or "") + str(result.exception or "")
    assert "Немає xlsx" in text
