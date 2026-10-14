import os
from pathlib import Path

from openpyxl import Workbook
from typer.testing import CliRunner

from adn.cli import _display_path, _resolve_fixes, _resolve_init_output, _resolve_market, _resolve_xlsx, app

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
    assert "--llm" in result.stdout
    assert "--no-llm" not in result.stdout
    assert "--sync-yaml" in result.stdout


def test_parse_offline(tiny_market, pet_xlsx, tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "vertex")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    out = tmp_path / "out.xlsx"
    result = runner.invoke(app, [
        "parse", str(pet_xlsx),
        "--market", str(tiny_market),
        "--output", str(out),
    ])
    assert result.exit_code == 0, result.stdout
    assert out.exists()
    assert "кластерів" in result.stdout
    assert "LLM      : вимкнено" in result.stdout


def test_parse_llm_requires_provider(tiny_market, pet_xlsx, tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "none")
    result = runner.invoke(app, [
        "parse", str(pet_xlsx),
        "--market", str(tiny_market),
        "--llm",
        "--output", str(tmp_path / "out.xlsx"),
    ])
    assert result.exit_code == 2
    assert "LLM_PROVIDER=vertex" in result.stdout


def test_sync_yaml_requires_fixes(pet_xlsx, tiny_market, tmp_path):
    result = runner.invoke(app, [
        "parse", str(pet_xlsx),
        "--market", str(tiny_market),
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
        "--fixes", str(prev),
        "--sync-yaml",
        "--output", str(out),
    ])
    assert result.exit_code == 0, result.stdout
    text = tiny_market.read_text(encoding="utf-8")
    assert "Whiskas: [Whiskas]" in text
    assert "yaml" in result.stdout
    assert "Whiskas" in result.stdout


def test_parse_two_files_merges(tiny_market, pet_xlsx, tmp_path):
    from openpyxl import load_workbook

    second = tmp_path / "in2.xlsx"
    second.write_bytes(pet_xlsx.read_bytes())
    out = tmp_path / "merged.xlsx"
    result = runner.invoke(app, [
        "parse", str(pet_xlsx), str(second),
        "--market", str(tiny_market),
        "--output", str(out),
    ])
    assert result.exit_code == 0, result.stdout
    assert out.exists()
    assert "Зшито 2 файли" in result.stdout
    wb = load_workbook(out, read_only=True, data_only=True)
    headers = [c.value for c in next(wb["result"].iter_rows(max_row=1))]
    assert "_source_file" in headers
    wb.close()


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
    assert "Дата виписки" in text
    assert "split: false" in text
    assert "fields:" in text


def _project(tmp_path: Path, pet_xlsx: Path, market_text: str) -> Path:
    root = tmp_path / "proj"
    (root / "data" / "input").mkdir(parents=True)
    (root / "markets").mkdir()
    (root / "data" / "input" / "feed.xlsx").write_bytes(pet_xlsx.read_bytes())
    (root / "markets" / "feed.yaml").write_text(market_text, encoding="utf-8")
    return root


def test_parse_short_names(tiny_market, pet_xlsx, tmp_path, monkeypatch):
    root = _project(tmp_path, pet_xlsx, tiny_market.read_text(encoding="utf-8"))
    monkeypatch.chdir(root)
    result = runner.invoke(app, ["parse", "feed", "-m", "feed"])
    assert result.exit_code == 0, result.stdout
    written = list((root / "data" / "output" / "feed").glob("*.xlsx"))
    assert written
    record = next(line for line in result.stdout.splitlines() if line.startswith("запис"))
    assert '"data/output/feed/' in record
    assert "__parse_" in record
    assert "\n" not in record


def test_parse_full_path_still_works(tiny_market, pet_xlsx, tmp_path):
    out = tmp_path / "out.xlsx"
    result = runner.invoke(app, [
        "parse", str(pet_xlsx),
        "--market", str(tiny_market),
        "--output", str(out),
    ])
    assert result.exit_code == 0, result.stdout
    assert out.exists()


def test_missing_short_name(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["parse", "немає-такого", "-m", "feed"])
    assert result.exit_code == 2
    assert "немає файла" in result.stdout


def test_fixes_latest_picks_newest(tiny_market, pet_xlsx, tmp_path, monkeypatch):
    root = _project(tmp_path, pet_xlsx, tiny_market.read_text(encoding="utf-8"))
    monkeypatch.chdir(root)
    folder = root / "data" / "output" / "feed"
    folder.mkdir(parents=True)
    old = folder / "old.xlsx"
    new = folder / "new.xlsx"
    for path, brand in ((old, "Старий"), (new, "Whiskas")):
        wb = Workbook()
        ws = wb.active
        ws.title = "unique"
        ws.append(["Представник", "ТМ", "_cluster"])
        ws.append(["Whiskas пауч для котів", brand, "cl-new"])
        wb.save(path)
    os.utime(old, (1_000, 1_000))
    os.utime(new, (2_000, 2_000))
    assert _resolve_fixes(Path("latest"), "feed").resolve() == new.resolve()
    result = runner.invoke(app, [
        "parse", "feed", "-m", "feed", "--fixes", "latest", "--sync-yaml",
    ])
    assert result.exit_code == 0, result.stdout
    text = (root / "markets" / "feed.yaml").read_text(encoding="utf-8")
    assert "Whiskas: [Whiskas]" in text


def test_init_short_names(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    src = root / "data" / "input"
    src.mkdir(parents=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "data"
    ws.append(["Номенклатура товарів/послуг", "Код УКТЗЕД", "ТМ"])
    ws.append(["Корм для собак Farmina 10 кг", "2309101100", "Фармина"])
    ws.append(["Корм для собак Farmina 2 кг", "2309101100", "Фармина"])
    wb.save(src / "еталон.xlsx")
    monkeypatch.chdir(root)
    result = runner.invoke(app, ["init", "еталон", "-o", "feed", "--gold"])
    assert result.exit_code == 0, result.stdout
    assert (root / "markets" / "feed.yaml").exists()
    assert '"markets/feed.yaml"' in result.stdout
    assert "adn parse <файл> -m feed" in result.stdout


def test_bare_names_do_not_override_explicit_paths(tmp_path, pet_xlsx, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "input").mkdir(parents=True)
    (tmp_path / "data" / "input" / "in.xlsx").write_bytes(b"not a workbook")
    assert _resolve_xlsx(pet_xlsx) == pet_xlsx
    market = tmp_path / "custom.yaml"
    market.write_text("title: x\n", encoding="utf-8")
    assert _resolve_market(market) == market
    assert _resolve_init_output(tmp_path / "out" / "feed.yaml") == tmp_path / "out" / "feed.yaml"


def test_display_path_is_quoted_link(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "data" / "output" / "ТПК Центр_raw.xlsx"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")
    text = _display_path(path)
    assert text.startswith('"[link=file://')
    assert text.endswith('[/link]"')
    assert "[link=file://" in text
    assert ">data/output/ТПК Центр_raw.xlsx</link>" in text or "[/link]" in text
    assert " " in text
    assert "\n" not in text


def test_init_raw_with_prompt_and_include(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    src = root / "data" / "input"
    src.mkdir(parents=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "data"
    ws.append(["Номенклатура товарів/послуг", "Код УКТЗЕД", "Кількість"])
    for _ in range(10):
        ws.append(["Сендвіч-панель стінова 100мм", "7308900000", 1])
    for _ in range(8):
        ws.append(["Z-профіль 32х100х32 1.5мм L=3.000м", "7216910000", 1])
    wb.save(src / "factory_raw.xlsx")
    monkeypatch.chdir(root)

    result = runner.invoke(app, [
        "init", "factory_raw",
        "-o", "profile_test",
        "--raw",
        "-p", "профіль",
    ])
    assert result.exit_code == 0, result.stdout
    target_yaml = root / "markets" / "profile_test.yaml"
    assert target_yaml.exists()
    content = target_yaml.read_text(encoding="utf-8")
    assert "721691" in content
    assert "section" in content
    assert "профіль" in content

