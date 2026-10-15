from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest
import yaml
from conftest import FakeLLM
from typer.testing import CliRunner

from adn import cli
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

    monkeypatch.setattr(cli, "_llm", lambda: FakeLLM(responder))
    args = [
        "pdv",
        "remove-redundant",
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
        def generate(self, *, system: str, prompt: str, schema: type) -> str:
            self.is_type = "TARGET CHARACTERISTIC: тип" in system
            return super().generate(system=system, prompt=prompt, schema=schema)

    def parse_responder(row: str, prompt: str) -> dict:
        if llm.is_type:
            dry = "сух" in row.lower()
            return {"pattern": "сух" if dry else "волог", "value": "сухий" if dry else "вологий"}
        brand = "Alpha" if "alpha" in row.lower() else "Beta"
        return {"pattern": brand, "value": brand}

    llm = PerField(parse_responder)
    monkeypatch.setattr(cli, "_llm", lambda: llm)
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
    args = ["pdv", "remove-redundant", "demo", "-c", str(project["config"]), "-f", str(project["source"])]
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 1
    assert "Колонку" in result.output
    assert "Traceback" not in result.output


def test_cli_validates_project_name(project: dict[str, Path]) -> None:
    args = ["pdv", "remove-redundant", "../evil", "-c", str(project["config"]), "-f", str(project["source"])]
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 2


def test_max_calls_zero_needs_no_credentials(project: dict[str, Path], monkeypatch) -> None:
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    args = ["pdv", "remove-redundant", "demo", "-c", str(project["config"]), "-f", str(project["source"])]
    result = runner.invoke(cli.app, [*args, "--max-calls", "0"])
    assert result.exit_code == 0, result.output
    assert "Не вирішено 4 рядків" in result.output
