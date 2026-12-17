from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest
import yaml
from conftest import FakeLLM
from typer.testing import CliRunner

from adn import cli
from adn.config import MarketConfig
from adn.engine import CatalogKey, ClipMode
from adn.tables import TableError, read_table, resolve_column, write_table

runner = CliRunner()
COLUMN = "Номенклатура товарів/послуг"

CONFIG = {
    "name": "Тестовий ринок",
    "description": "Тестовий опис.",
    "fields": {"бренд": "торгова марка", "тип": ["вологий", "сухий"]},
}


def test_write_read_roundtrip_keeps_columns_and_types(tmp_path: Path) -> None:
    frame = pl.DataFrame(
        {
            "n": [1, 2],
            "x": [1.5, None],
            "s": ["a\x00b\x1f", None],  # керівні символи, які Excel не приймає
            "include": [True, False],
        }
    )
    path = tmp_path / "out" / "f.xlsx"
    write_table(frame, path)
    back = read_table(path)
    assert back.columns == ["n", "x", "s", "include"]
    assert back["s"].to_list() == ["ab", None]
    assert back["n"].to_list() == [1, 2]


def test_resolve_column_tolerates_case_and_spaces_and_suggests() -> None:
    frame = pl.DataFrame({"Номенклатура  товарів/послуг": ["a"], "Інше": ["b"]})
    assert resolve_column(frame, "номенклатура товарів/послуг") == "Номенклатура  товарів/послуг"
    with pytest.raises(TableError, match="не знайдено"):
        resolve_column(frame, "нема такої")


def test_read_table_rejects_unsupported_files(tmp_path: Path) -> None:
    bad = tmp_path / "x.csv"
    bad.write_text("a,b\n1,2\n")
    with pytest.raises(TableError, match="xlsx"):
        read_table(bad)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(CONFIG, allow_unicode=True), encoding="utf-8")
    source = tmp_path / "raw.xlsx"
    write_table(
        pl.DataFrame(
            {
                "id": [1, 2, 3, 4],
                COLUMN: ["Корм сухий Alpha", "Корм вологий Beta", "Послуги доставки", "Корм сухий Alpha"],
            }
        ),
        source,
    )
    monkeypatch.chdir(tmp_path)
    return {"config": config, "source": source, "out": tmp_path / "data" / "output" / "demo"}


def test_full_pipeline_updates_same_file_in_place(
    project: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def responder(row: str, prompt: str) -> dict:
        low = row.lower()
        if "послуг" in low:
            return {"include_pattern": None, "exclude_pattern": "послуг"}
        return {"include_pattern": "корм", "exclude_pattern": None}

    monkeypatch.setattr(cli, "_llm", lambda command: FakeLLM(responder))
    args = [
        "pdv",
        "filter",
        "demo",
        "--config",
        str(project["config"]),
        "--file",
        str(project["source"]),
    ]
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0, result.output

    # ТОЙ ЖЕ ФАЙЛ оновлено на місці з колонкою include
    after_filter = read_table(project["source"])
    assert after_filter.columns == ["id", COLUMN, "include"]
    assert after_filter["include"].to_list() == [True, True, False, True]
    assert yaml.safe_load((project["out"] / "include_patterns.yml").read_text("utf-8")) == ["корм"]
    assert yaml.safe_load((project["out"] / "exclude_patterns.yml").read_text("utf-8")) == ["послуг"]

    class PerField(FakeLLM):
        def generate(self, *, system: str, prompt: str, schema: type, **kwargs) -> str:
            self.is_type = "TARGET CHARACTERISTIC: тип" in system
            return super().generate(system=system, prompt=prompt, schema=schema)

    def parse_responder(row: str, prompt: str) -> dict:
        if llm.is_type:
            dry = "сух" in row.lower()
            return {"pattern": "сух" if dry else "волог", "value": "сухий" if dry else "вологий"}
        brand = "Alpha" if "alpha" in row.lower() else "Beta"
        return {"pattern": brand, "value": brand}

    llm = PerField(parse_responder)
    monkeypatch.setattr(cli, "_llm", lambda command: llm)
    # Передаємо ТОЙ ЖЕ --file у команду parse
    args = ["pdv", "parse", "demo", "--config", str(project["config"]), "--file", str(project["source"])]
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0, result.output

    parsed = read_table(project["source"])
    assert parsed.columns == ["id", COLUMN, "include", "бренд", "тип"]
    assert parsed["бренд"].to_list() == ["Alpha", "Beta", None, "Alpha"]
    assert parsed["тип"].to_list() == ["сухий", "вологий", None, "сухий"]
    saved = yaml.safe_load((project["out"] / "patterns.yml").read_text("utf-8"))
    assert saved["бренд"] == {"Alpha": ["Alpha"], "Beta": ["Beta"]}
    assert saved["тип"] == {"сухий": ["сух"], "вологий": ["волог"]}


def test_cli_reports_errors_without_traceback(project: dict[str, Path]) -> None:
    write_table(pl.DataFrame({"id": [1], "Інше": ["x"]}), project["source"])
    args = ["pdv", "filter", "demo", "-c", str(project["config"]), "-f", str(project["source"])]
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 1
    assert "Колонку" in result.output
    assert "Traceback" not in result.output


def test_cli_validates_project_name(project: dict[str, Path]) -> None:
    args = ["pdv", "filter", "../evil", "-c", str(project["config"]), "-f", str(project["source"])]
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 2


def test_max_calls_zero_needs_no_credentials(project: dict[str, Path], monkeypatch) -> None:
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    args = ["pdv", "filter", "demo", "-c", str(project["config"]), "-f", str(project["source"])]
    result = runner.invoke(cli.app, [*args, "--max-calls", "0"])
    assert result.exit_code == 0, result.output
    assert "Не вирішено 4 рядків" in result.output


def test_customs_source_narrows_prompt_without_changing_pdv() -> None:
    market = MarketConfig.model_validate({"name": "A", "description": "B"})
    pdv = cli._options(500, cli.PDV, market)
    assert pdv.prompt_chars == 4000
    assert pdv.examples == 4
    assert pdv.retries == 2
    assert pdv.catalog_key is CatalogKey.FULL
    assert pdv.clip_mode is ClipMode.HEAD

    customs = cli._options(500, cli.CUSTOMS, market)
    assert customs.prompt_chars == 6000
    assert customs.examples == 1
    assert customs.retries == 1
    assert customs.catalog_key is CatalogKey.STABLE
    assert customs.clip_mode is ClipMode.ENDS


def test_customs_filter_reads_ccd_sd_txt_not_pdv_column(
    project: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    customs = project["source"].with_name("customs.xlsx")
    write_table(
        pl.DataFrame(
            {
                "id": [1, 2],
                "CCD_SD_TXT": ["Плити мінераловатні IZOVAT", "Серветки целюлозні"],
            }
        ),
        customs,
    )

    def responder(row: str, prompt: str) -> dict:
        if "сервет" in row.lower():
            return {"include_pattern": None, "exclude_pattern": "сервет"}
        return {"include_pattern": "мінераловат", "exclude_pattern": None}

    monkeypatch.setattr(cli, "_llm", lambda command: FakeLLM(responder))
    args = ["customs", "filter", "demo", "-c", str(project["config"]), "-f", str(customs)]
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert "CCD_SD_TXT" in result.output
    after = read_table(customs)
    assert after.columns == ["id", "CCD_SD_TXT", "include"]
    assert after["include"].to_list() == [True, False]

    pdv = runner.invoke(cli.app, ["pdv", "filter", "demo", "-c", str(project["config"]), "-f", str(customs)])
    assert pdv.exit_code == 1
    assert "Колонку" in pdv.output


def test_time_formatting() -> None:
    from adn.ui import clock, duration

    assert clock(7.9) == "0:07"
    assert clock(754) == "12:34"
    assert clock(3723) == "1:02:03"
    assert duration(0.42) == "0.4 с"
    assert duration(42) == "42 с"
    assert duration(185) == "3 хв 05 с"
    assert duration(3720) == "1 год 02 хв"


def test_progress_clock_keeps_running_after_task_completes(monkeypatch: pytest.MonkeyPatch) -> None:
    from rich.progress import Progress

    from adn import ui

    now = [100.0]
    monkeypatch.setattr(ui.time, "monotonic", lambda: now[0])
    column = ui._WallClockColumn()
    progress = Progress()
    task_id = progress.add_task("x", total=1)
    progress.update(task_id, completed=1)  # завдання «завершене» — вбудований таймер став би
    task = progress.tasks[0]
    now[0] += 65
    assert column.render(task).plain == "1:05"


def test_init_creates_workspace_and_keeps_existing_files(tmp_path: Path) -> None:
    root = tmp_path / "work"
    result = runner.invoke(cli.app, ["init", str(root)])
    assert result.exit_code == 0, result.output
    for rel in ("configs", "data/input", "data/output", ".env"):
        assert (root / rel).exists()
    examples = sorted(p.name for p in (root / "configs/examples/customs").glob("*.yaml"))
    assert "thermal-insulation.config.yaml" in examples
    assert (root / ".env").read_text(encoding="utf-8").startswith("# ")  # Cyrillic template, UTF-8

    (root / ".env").write_text("GEMINI_API_KEY=secret\n", encoding="utf-8")
    again = runner.invoke(cli.app, ["init", str(root)])
    assert again.exit_code == 0
    assert (root / ".env").read_text(encoding="utf-8") == "GEMINI_API_KEY=secret\n"
    assert "створено 0" in again.output


def test_init_example_configs_load(tmp_path: Path) -> None:
    from adn.config import load_config

    runner.invoke(cli.app, ["init", str(tmp_path)])
    for path in (tmp_path / "configs/examples").rglob("*.yaml"):
        load_config(path, require_fields=True)


def test_rows_waiting_for_review_are_not_a_reason_to_rerun(
    project: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Рядки з пропозицією на review — не «ліміт або збій»: без поради повторити parse, без повтору
    в adn run (unfinished = 0), а в таблиці — «на review»."""
    single = {**CONFIG, "fields": {"тип": ["вологий", "сухий"]}}
    project["config"].write_text(yaml.safe_dump(single, allow_unicode=True), encoding="utf-8")
    # Шаблону «гранули» немає в рядку — пропозиція йде на review.
    monkeypatch.setattr(
        cli, "_llm", lambda command: FakeLLM(lambda row, prompt: {"pattern": "гранули", "value": "сухий"})
    )
    args = ["pdv", "parse", "demo", "--config", str(project["config"]), "--file", str(project["source"])]
    result = runner.invoke(cli.app, [*args, "--max-calls", "50"])
    assert result.exit_code == 0, result.output
    assert "на review" in result.output and "чекають рішення" in result.output
    assert "Частину рядків не розібрано" not in result.output

    step = cli._run_parse("demo", project["config"], project["source"], None, None, 50, False, cli.PDV)
    assert step.unfinished == 0 and step.pending == 3
