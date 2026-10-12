from typer.testing import CliRunner

from adn.cli import app

runner = CliRunner()


def test_root_help_ukrainian_scenarios():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "новий файл профілю" in result.stdout
    assert "новий профіль" in result.stdout
    assert "місяць" not in result.stdout
    assert "ринок" not in result.stdout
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


def test_menu_doctor_resolves_options():
    """Меню doctor не підставляє профіль з оточення."""
    from adn.cli import _invoke_menu
    try:
        _invoke_menu(["doctor"])
    except SystemExit as exc:
        assert exc.code in (0, None)


def test_run_requires_project_flag(monkeypatch):
    monkeypatch.setenv("ADN_PROJECT", "projects/thermal-insulation-ua")
    monkeypatch.setenv("NORMALIZER_PROJECT", "projects/thermal-insulation-ua")
    result = runner.invoke(app, ["run", "--yes"])
    assert result.exit_code != 0
    text = (result.stdout or "") + (result.stderr or "")
    assert "--project" in text


def test_doctor_ignores_env_project(monkeypatch):
    monkeypatch.setenv("ADN_PROJECT", "projects/thermal-insulation-ua")
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0
    assert "перевірка yaml" not in result.stdout
    assert "thermal-insulation" not in result.stdout


def test_run_without_terminal_lists_projects():
    result = runner.invoke(app, ["run", "--yes"])
    assert result.exit_code != 0
    text = (result.stdout or "") + (result.stderr or "") + str(result.exception or "")
    assert "projects/thermal-insulation-ua" in text


def test_session_keeps_project_and_survives_errors(monkeypatch):
    from adn import cli

    menu = iter(["check", "open", "switch", "check", "exit"])
    picks = iter(["projects/a", "projects/b"])
    asked, calls = [], []

    def fake_ask(current=None):
        asked.append(current)
        return next(picks)

    def fake_invoke(argv):
        calls.append(argv)
        raise SystemExit("помилка команди")

    monkeypatch.setattr(cli, "_session_menu", lambda project: next(menu))
    monkeypatch.setattr(cli, "_ask_project", fake_ask)
    monkeypatch.setattr(cli, "_invoke_menu", fake_invoke)
    monkeypatch.setattr(cli.ctx, "project_title", lambda path: "t")
    cli._session(None)
    assert calls == [
        ["project", "check", "--project", "projects/a"],
        ["open", "--project", "projects/a"],
        ["project", "check", "--project", "projects/b"],
    ]
    assert asked == [None, "projects/a"]


def test_explore_replaces_profile_but_old_name_works():
    help_text = runner.invoke(app, ["--help"]).stdout
    assert "explore" in help_text
    assert " profile " not in help_text
    assert runner.invoke(app, ["explore", "--help"]).exit_code == 0
    assert runner.invoke(app, ["profile", "--help"]).exit_code == 0


def test_paths_shown_short_and_linked():
    from adn import cli, ctx
    out = ctx.ROOT / "data" / "output" / "demo" / "Мій файл (1).xlsx"
    assert ctx.rel(out) == "data/output/demo/Мій файл (1).xlsx"
    assert ctx.shell_arg(out) == '"data/output/demo/Мій файл (1).xlsx"'
    link = cli._link(out)
    assert link.startswith("[link=file:")
    assert "data/output/demo/" in link
    assert str(ctx.ROOT) not in link.split("]", 1)[1]


def test_list_projects_skips_template():
    from adn import ctx
    rels = [rel for rel, _ in ctx.list_projects()]
    assert "projects/thermal-insulation-ua" in rels
    assert not any(r.startswith("projects/_") for r in rels)


def test_doctor_checks_given_project(pilot):
    result = runner.invoke(app, ["doctor", "--project", str(pilot)])
    assert result.exit_code == 0
    assert "перевірка yaml: OK" in result.stdout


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
    assert "data/output/demo/file__run_2026-09-30_1200.xlsx" in printed
    assert str(tmp_path) not in printed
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
    assert "Немає результату обробки" in text
