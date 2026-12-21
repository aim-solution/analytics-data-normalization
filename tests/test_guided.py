"""`adn run`: керований режим (діалог, порядок кроків, повтори, помилки)."""

from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest
import typer
import yaml
from conftest import FakeLLM, lookup_mismatches
from typer.testing import CliRunner

from adn import cli, guided, onboarding
from adn.steps import StepResult
from adn.tables import read_table, write_table
from adn.workspace import init_workspace

runner = CliRunner()
PDV_COLUMN = "Номенклатура товарів/послуг"
CONFIG = {
    "name": "Тестовий ринок",
    "description": "Тестовий опис.",
    "fields": {"бренд": "торгова марка", "тип": ["вологий", "сухий"]},
}


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Робоча папка з однією таблицею ПДВ і власним конфігом; доступ до LLM «вже налаштований»."""
    monkeypatch.chdir(tmp_path)
    init_workspace(tmp_path)
    (tmp_path / "configs" / "market.config.yaml").write_text(
        yaml.safe_dump(CONFIG, allow_unicode=True), encoding="utf-8"
    )
    write_table(
        pl.DataFrame(
            {
                "id": [1, 2, 3, 4],
                PDV_COLUMN: ["Корм сухий Alpha", "Корм вологий Beta", "Послуги доставки", "Корм сухий Alpha"],
            }
        ),
        tmp_path / "data" / "input" / "raw.xlsx",
    )
    monkeypatch.setattr(onboarding, "ensure_ready", lambda root, online=True: None)
    return tmp_path


def invoke(answers: list[str], *extra: str):
    return runner.invoke(cli.app, ["run", *extra], input="\n".join(answers) + "\n")


class Calls:
    """Підміна кроків: запам'ятовує порядок і аргументи, віддає заготовлені підсумки."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **results: list[StepResult]) -> None:
        self.log: list[tuple[str, dict]] = []
        self.results = {k: list(v) for k, v in results.items()}
        for name in ("filter", "split", "parse"):
            monkeypatch.setattr(cli, f"_run_{name}", self._make(name))
        monkeypatch.setattr(
            cli, "_run_review", lambda project, approve_all: self.log.append(("review", {"project": project}))
        )

    def _make(self, name: str):
        def step(project, config, file, output, *args):
            queue = self.results.get(name)
            rest = args[1:] if name == "parse" else args  # parse має ще `only`
            entry = {
                "project": project,
                "file": file,
                "output": output,
                "max_calls": rest[0],
                "fresh": rest[1],
                "research": rest[3] if len(rest) > 3 else False,
                "max_search": rest[4] if len(rest) > 4 else 0,
            }
            self.log.append((name, entry))
            return queue.pop(0) if queue else StepResult()

        return step

    @property
    def order(self) -> list[str]:
        return [name for name, _ in self.log]


# ── допоміжні ─────────────────────────────────────────────────────────────────────────────


def test_default_project_makes_a_valid_name() -> None:
    assert guided.default_project("ТПК Центр_raw (1)") == "ТПК Центр_raw _1_"
    assert guided.default_project("***") == "_"
    assert guided.default_project(" . ") == "project"
    assert cli._check_project(guided.default_project("a/b: c"))


def test_list_inputs_skips_excel_lock_files(work: Path) -> None:
    inputs = work / "data" / "input"
    (inputs / "~$raw.xlsx").write_text("lock")
    (inputs / "notes.txt").write_text("x")
    (inputs / "B.xlsx").write_bytes(b"")
    assert [p.name for p in guided.list_inputs(inputs)] == ["B.xlsx", "raw.xlsx"]


def test_list_configs_puts_own_first_then_source_examples(work: Path) -> None:
    labels = [label for _, label in guided.list_configs(work, "pdv")]
    assert labels[0] == "configs/market.config.yaml"
    assert "приклад: configs/examples/pdv/pet-feed.config.yaml" in labels
    assert not any("customs/" in label for label in labels)
    assert any(label.endswith("generic-annotated.config.yaml") for label in labels)


def test_source_is_detected_from_header(work: Path) -> None:
    sources = {"pdv": cli.PDV, "customs": cli.CUSTOMS}
    assert guided.detect_source(work / "data" / "input" / "raw.xlsx", sources) == "pdv"
    other = work / "data" / "input" / "c.xlsx"
    write_table(pl.DataFrame({"ccd_sd_txt ": ["x"]}), other)  # регістр і пробіли не заважають
    assert guided.detect_source(other, sources) == "customs"
    write_table(pl.DataFrame({"щось": ["x"]}), other)
    assert guided.detect_source(other, sources) is None


# ── повний цикл ───────────────────────────────────────────────────────────────────────────


def test_pdv_run_end_to_end_leaves_original_untouched(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def filter_llm(row: str, prompt: str) -> dict:
        if "послуг" in row.lower():
            return {"include_pattern": None, "exclude_pattern": "послуг"}
        return {"include_pattern": "корм", "exclude_pattern": None}

    class Parse(FakeLLM):
        def generate(self, *, system: str, prompt: str, schema: type, **kwargs) -> str:
            self.is_type = "TARGET CHARACTERISTIC: тип" in system
            return super().generate(system=system, prompt=prompt, schema=schema)

    def parse_llm(row: str, prompt: str) -> dict:
        if parse.is_type:
            dry = "сух" in row.lower()
            return {"pattern": "сух" if dry else "волог", "value": "сухий" if dry else "вологий"}
        brand = "Alpha" if "alpha" in row.lower() else "Beta"
        return {"pattern": brand, "value": brand}

    parse = Parse(parse_llm)
    monkeypatch.setattr(cli, "_llm", lambda command: FakeLLM(filter_llm) if command == "filter" else parse)

    # файл №1, конфіг №1 (власний), назва проєкту за замовчуванням, «Запустити?» так
    result = invoke(["1", "1", "", "y"])
    assert result.exit_code == 0, result.output
    assert "Реєстр ПДВ" in result.output  # джерело визначено без питання

    produced = read_table(work / "data" / "output" / "raw" / "raw_result.xlsx")
    assert produced["include"].to_list() == [True, True, False, True]
    assert produced["бренд"].to_list() == ["Alpha", "Beta", None, "Alpha"]
    assert read_table(work / "data" / "input" / "raw.xlsx").columns == ["id", PDV_COLUMN]


def test_customs_runs_filter_split_parse_in_order(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_table(pl.DataFrame({"CCD_SD_TXT": ["Кабель 5 шт"]}), work / "data" / "input" / "raw.xlsx")
    calls = Calls(monkeypatch)
    result = invoke(["1", "1", "", "y"])
    assert result.exit_code == 0, result.output
    assert calls.order == ["filter", "split", "parse"]
    first, second, third = (entry for _, entry in calls.log)
    # перший крок читає вихідний файл і пише результат; наступні доповнюють результат на місці
    assert first["file"].name == "raw.xlsx" and first["output"].name == "raw_result.xlsx"
    assert second["file"].name == third["file"].name == "raw_result.xlsx"
    assert second["output"] is None and third["output"] is None


def test_pdv_has_no_split_step(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch)
    assert invoke(["1", "1", "", "y"]).exit_code == 0
    assert calls.order == ["filter", "parse"]


def test_declining_the_plan_runs_nothing(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch)
    assert invoke(["1", "1", "", "n"]).exit_code == 0
    assert calls.order == []


def test_max_calls_is_passed_to_every_step(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch)
    invoke(["1", "1", "", "y"], "--max-calls", "7")
    assert [entry["max_calls"] for _, entry in calls.log] == [7, 7]


# ── повтори, review, помилки ──────────────────────────────────────────────────────────────


def test_unfinished_rows_offer_a_rerun_in_place(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch, filter=[StepResult(unfinished=3), StepResult(unfinished=0)])
    result = invoke(["1", "1", "", "y", "y"])
    assert result.exit_code == 0, result.output
    assert calls.order == ["filter", "filter", "parse"]
    rerun = calls.log[1][1]
    assert rerun["file"].name == "raw_result.xlsx" and rerun["output"] is None


def test_rerun_stops_when_there_is_no_progress(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch, parse=[StepResult(unfinished=5), StepResult(unfinished=5)])
    result = invoke(["1", "1", "", "y", "y"])
    assert calls.order.count("parse") == 2
    assert "Прогресу немає" in result.output


def test_pending_proposals_can_be_reviewed_and_applied_without_llm(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = Calls(monkeypatch, parse=[StepResult(pending=2), StepResult()])
    result = invoke(["1", "1", "", "y", "y"])
    assert result.exit_code == 0, result.output
    assert calls.order == ["filter", "parse", "review", "parse"]
    assert calls.log[-1][1]["max_calls"] == 0  # --max-calls 0: рішення застосовано без LLM


def test_pending_review_can_be_postponed(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch, parse=[StepResult(pending=2)])
    assert invoke(["1", "1", "", "y", "n"]).exit_code == 0
    assert "review" not in calls.order


def test_failed_step_explains_how_to_resume(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Calls(monkeypatch)

    def boom(*args, **kwargs):
        raise typer.Exit(1)

    monkeypatch.setattr(cli, "_run_filter", boom)
    result = invoke(["1", "1", "", "y"])
    assert result.exit_code == 1
    assert "Крок filter не завершено" in result.output and "adn run" in result.output


def test_existing_project_can_be_continued_or_reset(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = work / "data" / "output" / "raw"
    saved.mkdir(parents=True)
    (saved / "include_patterns.yml").write_text("- корм\n", encoding="utf-8")
    calls = Calls(monkeypatch)
    # «Почати з нуля?» ні → fresh=False у кроках
    assert invoke(["1", "1", "", "n", "y"]).exit_code == 0
    assert calls.log[0][1]["fresh"] is False
    # так → fresh=True у першому виклику кожного кроку
    calls2 = Calls(monkeypatch)
    assert invoke(["1", "1", "", "y", "y"]).exit_code == 0
    assert calls2.log[0][1]["fresh"] is True


def test_invalid_project_name_is_asked_again(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch)
    assert invoke(["1", "1", "a/b", "ok", "y"]).exit_code == 0
    assert calls.log[0][1]["project"] == "ok"


# ── вхідні дані й конфіг ──────────────────────────────────────────────────────────────────


def test_empty_input_folder_can_be_quit(work: Path) -> None:
    (work / "data" / "input" / "raw.xlsx").unlink()
    (work / "data" / "input" / "old.xls").write_text("x")
    result = invoke(["3"])
    assert result.exit_code == 0
    assert "немає файлів xlsx" in result.output and "old.xls" in result.output


def test_file_can_be_given_by_pasted_path(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    elsewhere = work / "elsewhere.xlsx"
    write_table(pl.DataFrame({PDV_COLUMN: ["Корм"]}), elsewhere)
    calls = Calls(monkeypatch)
    # у списку два файли + «Інший файл» = №3; шлях у лапках, як після перетягування файла в термінал
    write_table(pl.DataFrame({PDV_COLUMN: ["x"]}), work / "data" / "input" / "second.xlsx")
    assert invoke(["3", f"'{elsewhere}'", "1", "", "y"]).exit_code == 0
    assert calls.log[0][1]["file"] == elsewhere


def test_unknown_source_is_asked(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_table(pl.DataFrame({"Опис": ["x"]}), work / "data" / "input" / "raw.xlsx")
    result = invoke(["1", "2", "1"])  # «Митні декларації»; конфіг №1; колонки CCD_SD_TXT у файлі немає
    assert "Тип даних у файлі" in result.output
    assert result.exit_code == 1 and "CCD_SD_TXT" in result.output


def test_invalid_config_stops_with_pointer_to_check(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (work / "configs" / "market.config.yaml").write_text("name: М\n", encoding="utf-8")
    calls = Calls(monkeypatch)
    result = invoke(["1", "1"])
    assert result.exit_code == 1 and "check-config" in result.output
    assert calls.order == []


def test_wrong_description_column_stops_before_any_llm_call(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_table(pl.DataFrame({"Опис": ["x"]}), work / "data" / "input" / "raw.xlsx")
    calls = Calls(monkeypatch)
    result = invoke(["1", "1", "1"])  # файл; джерело не визначено → ПДВ (№1); конфіг №1
    assert calls.order == []
    assert result.exit_code == 1 and "не знайдено" in result.output


# ── папка ще не підготовлена ──────────────────────────────────────────────────────────────


def test_run_in_bare_folder_asks_before_creating_structure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(onboarding, "ensure_ready", lambda root, online=True: None)
    declined = invoke(["n"])
    assert declined.exit_code == 0 and not (tmp_path / "data").exists()

    accepted = invoke(["y", "3"])  # створити; далі в data/input порожньо → «Вийти»
    assert accepted.exit_code == 0
    assert (tmp_path / ".env").is_file() and (tmp_path / "docs" / "cheatsheet.md").is_file()


def test_run_in_prepared_folder_does_not_restore_deleted_examples(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    shutil.rmtree(work / "configs" / "examples")
    (work / "data" / "input" / "raw.xlsx").unlink()
    invoke(["3"])
    assert not (work / "configs" / "examples").exists()


# ── дослідження (Catalog) ─────────────────────────────────────────────────────────────────


def test_research_is_not_offered_when_nothing_is_empty(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch, parse=[StepResult(unfilled=0)])
    result = invoke(["1", "1", "", "y"])
    assert result.exit_code == 0, result.output
    assert "Дослідити" not in result.output and calls.order == ["filter", "parse"]


def test_research_is_declined_by_default(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch, parse=[StepResult(unfilled=3)])
    result = invoke(["1", "1", "", "y", ""])  # Enter на «Дослідити?» — типова відповідь «Ні»
    assert result.exit_code == 0, result.output
    assert "Дослідити" in result.output and calls.order == ["filter", "parse"]


def test_research_groups_first_and_searches_only_after_second_consent(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "_search_price", lambda: 14.0)
    calls = Calls(monkeypatch, parse=[StepResult(unfilled=3), StepResult(searchable=4), StepResult()])
    result = invoke(["1", "1", "", "y", "y", "y"])
    assert result.exit_code == 0, result.output
    assert calls.order == ["filter", "parse", "parse", "parse"]
    groups, search = calls.log[2][1], calls.log[3][1]
    # поля заново не питаються; спершу групи без пошуку, потім пошук у межах оцінки
    assert (groups["max_calls"], groups["research"], groups["max_search"]) == (0, True, 0)
    assert (search["max_calls"], search["research"], search["max_search"]) == (0, True, 8)
    assert "До 8 запитів Google ≈ $0.11" in result.output


def test_search_can_be_declined_after_grouping(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_search_price", lambda: None)
    calls = Calls(monkeypatch, parse=[StepResult(unfilled=3), StepResult(searchable=2)])
    result = invoke(["1", "1", "", "y", "y", ""])
    assert result.exit_code == 0, result.output
    assert calls.order == ["filter", "parse", "parse"]
    assert "ціну не задано" in result.output


def test_review_comes_before_research(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch, parse=[StepResult(pending=1, unfilled=3), StepResult(unfilled=2)])
    result = invoke(["1", "1", "", "y", "y", ""])
    assert result.exit_code == 0, result.output
    assert calls.order == ["filter", "parse", "review", "parse"]
    assert "2 рядків мають порожні" in result.output  # підсумок — після застосування review


def test_catalog_edit_survives_the_next_run(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Повний цикл на справжньому рушії: пошук → правка в Catalog → новий adn run → правка на місці."""
    from openpyxl import load_workbook
    from test_research import CONFIG as RESEARCH_CONFIG
    from test_research import ROWS, answers, found

    (work / "configs" / "market.config.yaml").write_text(
        yaml.safe_dump(RESEARCH_CONFIG, allow_unicode=True), encoding="utf-8"
    )
    write_table(pl.DataFrame({"id": [1, 2, 3], PDV_COLUMN: ROWS}), work / "data" / "input" / "raw.xlsx")

    def filter_llm(row: str, prompt: str) -> dict:
        return {"include_pattern": "Плита" if "Плита" in row else "Вата", "exclude_pattern": None}

    def llm(command: str) -> FakeLLM:
        if command == "filter":
            return FakeLLM(filter_llm)
        return FakeLLM(answers, by_system=True, researcher=found)

    monkeypatch.setattr(cli, "_llm", llm)
    monkeypatch.setattr(cli, "_search_price", lambda: None)
    first = invoke(["1", "1", "", "y", "y", "y"])  # запуск, дослідити, шукати
    assert first.exit_code == 0, first.output
    result = work / "data" / "output" / "raw" / "raw_result.xlsx"
    assert read_table(result)["густина (кг/м³)"].to_list() == [110.0, 110.0, None]
    assert lookup_mismatches(result) == []

    book = load_workbook(result)
    catalog = book["Catalog"]
    header = [c.value for c in catalog[1]]
    catalog.cell(2, header.index("густина (кг/м³)") + 1).value = 95  # аналітик виправляє групу
    book.save(result)

    second = invoke(["1", "1", "", "n", "y", ""])  # продовжити проєкт, запуск, не досліджувати
    assert second.exit_code == 0, second.output
    assert "Правки з Catalog" in second.output
    assert read_table(result)["густина (кг/м³)"].to_list() == [95.0, 95.0, None]
    assert lookup_mismatches(result) == []
    assert (result.parent / "raw_result.prev.xlsx").is_file()


def test_busy_result_stops_the_run_before_the_backup_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Файл відкрито в Excel (Windows не дає його записати): adn run зупиняється одразу, а попередня
    копія .prev.xlsx лишається — інакше її затерла б копія того самого файлу, а запуск усе одно впав."""
    import builtins

    from adn import tables

    result = tmp_path / "p_result.xlsx"
    backup = tmp_path / "p_result.prev.xlsx"
    write_table(pl.DataFrame({"a": ["новий"]}), result)
    write_table(pl.DataFrame({"a": ["попередня копія"]}), backup)
    real_open = builtins.open

    def locked(path, mode="r", *args, **kwargs):
        if Path(path) == result and any(m in mode for m in "wa+"):
            raise PermissionError(13, "The process cannot access the file")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(tables, "open", locked, raising=False)
    with pytest.raises(typer.Exit) as stop:
        cli._keep_result_edits("p", tmp_path / "config.yaml", result)
    assert stop.value.exit_code == 1
    assert read_table(backup)["a"].to_list() == ["попередня копія"]
    assert read_table(result)["a"].to_list() == ["новий"]
