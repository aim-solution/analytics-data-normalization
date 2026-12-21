from __future__ import annotations

import re
from pathlib import Path

import polars as pl
import pytest
import yaml
from conftest import FakeLLM, lookup_mismatches
from openpyxl import load_workbook
from typer.testing import CliRunner

from adn import cli, research
from adn.config import MarketConfig
from adn.derive import DerivedStore
from adn.engine import LoopOptions
from adn.llm import ResearchFindings, ResearchSource, Usage
from adn.parsing import parse_fields
from adn.research import (
    GROUP_COLUMN,
    OPEN_COLUMN,
    WRITTEN_PREFIX,
    ResearchStore,
    apply_catalog_edits,
    catalog_sheet,
    cell_of,
    group_id,
    value_of_cell,
)
from adn.rules import PendingStore, RowMarks, ValuePatterns, row_key
from adn.tables import read_table, write_table

COLUMN = "Номенклатура товарів/послуг"
CONFIG = {
    "name": "Тестовий ринок",
    "description": "Тестовий опис.",
    "fields": {
        "бренд": "торгова марка",
        "густина": {"type": "measure", "hint": "густина в кг/м³, наприклад «35 кг/м³»"},
        "тип": ["SW", "GW"],
    },
}
SOURCE = ResearchSource(title="izovat.example", url="https://izovat.example/fasad")
ROWS = ["Плита Izovat Fasad 10 SW", "Плита Izovat Fasad 10 SW товщ.", "Вата скло GW без марки"]


def found(prompt: str) -> ResearchFindings:
    return ResearchFindings(text="Izovat Fasad 10 — 110 кг/м³ (сайт виробника).", sources=(SOURCE,))


def _listed(prompt: str) -> dict[int, str]:
    """Рядки промпту групування: id → текст."""
    return {int(m.group(1)): m.group(2) for m in re.finditer(r"^\[(\d+)\] (.+)$", prompt, re.M)}


def grouping(prompt: str, *, fields: tuple[str, ...] = ("густина",)) -> dict:
    """Модель групування: описи Izovat — одна група; без марки — шукати нема за чим."""
    ids = _listed(prompt)
    izovat = [i for i, text in ids.items() if "Izovat" in text]
    other = [i for i in ids if i not in izovat]
    groups = []
    if izovat:
        groups.append({"subject": "IZOVAT Fasad 10", "rows": izovat, "researchable": True, "fields": fields})
    if other:
        groups.append({"subject": "скловата без марки", "rows": other, "researchable": False})
    return {"groups": groups}


def answers(row: str, prompt: str, system: str, *, density: str = "110 кг/м³", group=grouping) -> dict:
    """Модель parse + групування + структура: бренд і тип — з тексту, густини в описах немає."""
    if "ROWS TO GROUP" in prompt:
        return group(prompt)
    if "RESEARCH NOTE" in prompt:
        item = {"field": "густина", "value": density, "basis": "сайт виробника", "confidence": "Medium"}
        return {"items": [item]}
    if "TARGET CHARACTERISTIC: тип" in system:
        kind = "SW" if "SW" in row else "GW"
        return {"pattern": kind, "value": kind}
    if "TARGET CHARACTERISTIC: бренд" in system:
        return (
            {"pattern": "Izovat", "value": "IZOVAT"}
            if "Izovat" in row
            else {"pattern": "Вата", "value": None}
        )
    return {"pattern": "Плита" if "Плита" in row else "Вата", "value": None}  # густина


def _parse(tmp_path: Path, llm: FakeLLM, *, max_search: int = 10, frame: pl.DataFrame | None = None):
    store = ResearchStore(tmp_path / "research.yml").load()
    result = parse_fields(
        frame if frame is not None else pl.DataFrame({COLUMN: ROWS}),
        COLUMN,
        MarketConfig.model_validate(CONFIG),
        llm,
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(research=True, max_search=max_search),
        marks=RowMarks(tmp_path / "rows.yml"),
        research=store,
    )
    return result, store


def test_rows_of_one_product_line_share_one_search(tmp_path: Path) -> None:
    llm = FakeLLM(answers, by_system=True, researcher=found)
    result, store = _parse(tmp_path, llm)

    assert result.frame["густина (кг/м³)"].to_list() == [110.0, 110.0, None]
    [prompt] = llm.research_prompts  # один пошук на групу, а не на опис
    assert "PRODUCT:\nIZOVAT Fasad 10" in prompt and "CHARACTERISTICS TO FIND:\n- густина" in prompt
    assert "бренд=IZOVAT" in prompt  # вирішені значення членів групи — як контекст
    report = result.research
    assert report is not None and (report.groups, report.searched, report.unsearchable) == (2, 1, 1)
    gid = group_id("IZOVAT Fasad 10")
    assert result.frame["adn_group"].to_list()[:2] == [gid, gid]
    [cells] = result.research_cells
    assert cells.rows.to_list() == [True, True, False]

    saved = yaml.safe_load((tmp_path / "research.yml").read_text(encoding="utf-8"))["groups"][gid]
    assert saved["values"]["густина"]["value"] == "110 кг/м³"
    assert saved["values"]["густина"]["sources"] == [{"title": SOURCE.title, "url": SOURCE.url}]

    # Повторний запуск: групи й значення — з research.yml, жодного виклику.
    again = parse_fields(
        pl.DataFrame({COLUMN: ROWS}),
        COLUMN,
        MarketConfig.model_validate(CONFIG),
        FakeLLM(lambda *_: pytest.fail("LLM не потрібна"), by_system=True),
        ValuePatterns(tmp_path / "patterns.yml").load(),
        LoopOptions(max_calls=0, research=True, max_search=10),
        marks=RowMarks(tmp_path / "rows.yml").load(),
        research=ResearchStore(store.path).load(),
    )
    assert again.frame["густина (кг/м³)"].to_list() == [110.0, 110.0, None]


def test_unsearchable_group_and_field_outside_group_fields_are_not_searched(tmp_path: Path) -> None:
    llm = FakeLLM(
        lambda r, p, s: answers(r, p, s, group=lambda prompt: grouping(prompt, fields=())),
        by_system=True,
        researcher=found,
    )
    result, store = _parse(tmp_path, llm)
    assert llm.research_prompts == []
    sheet = catalog_sheet(store, MarketConfig.model_validate(CONFIG).field_specs(), result.research)
    density = sheet.header.index("густина (кг/м³)")
    notes = {row[0].value: row[density].note for row in sheet.rows}
    assert notes["IZOVAT Fasad 10"] == research._NOT_FOR_SUBJECT
    assert notes["скловата без марки"] == research._NOT_SEARCHABLE


def test_row_without_any_decided_characteristic_is_not_grouped(tmp_path: Path) -> None:
    config = MarketConfig.model_validate(
        {
            "name": "A",
            "description": "B",
            "fields": {"бренд": "марка", "густина": CONFIG["fields"]["густина"]},
        }
    )

    def nothing(row: str, prompt: str) -> dict:
        if "ROWS TO GROUP" in prompt:
            pytest.fail("опис без жодної ознаки не групується")
        return {"pattern": "Щось", "value": None}

    result = parse_fields(
        pl.DataFrame({COLUMN: ["Щось незрозуміле 5"]}),
        COLUMN,
        config,
        FakeLLM(nothing),
        ValuePatterns(None),
        LoopOptions(research=True, max_search=10),
    )
    assert result.research is not None and (result.research.skipped, result.research.groups) == (1, 0)


def test_rows_left_out_by_grouping_are_asked_again(tmp_path: Path) -> None:
    calls: list[dict[int, str]] = []

    def partial(prompt: str) -> dict:
        ids = _listed(prompt)
        calls.append(ids)
        if len(calls) == 1:  # перша відповідь пропускає опис без марки
            izovat = [i for i, text in ids.items() if "Izovat" in text]
            return {"groups": [{"subject": "IZOVAT Fasad 10", "rows": izovat, "fields": ["густина"]}]}
        return grouping(prompt)

    llm = FakeLLM(lambda r, p, s: answers(r, p, s, group=partial), by_system=True, researcher=found)
    result, _store = _parse(tmp_path, llm)
    assert [list(c.values()) for c in calls][1] == ["Вата скло GW без марки"]
    assert result.research is not None and result.research.ungrouped == 0


def test_max_search_budget_stops_before_next_group(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(research, "RESEARCH_WORKERS", 1)
    rows = ["Плита Izovat Fasad 10 SW", "Плита Izovat Fasad 10 SW товщ.", "Плита Paroc eXtra SW"]

    def two_lines(prompt: str) -> dict:
        ids = _listed(prompt)
        lines = {"IZOVAT Fasad 10": "Izovat", "PAROC eXtra": "Paroc"}
        return {
            "groups": [
                {"subject": subject, "rows": [i for i, t in ids.items() if word in t], "fields": ["густина"]}
                for subject, word in lines.items()
            ]
        }

    def parse_answer(row: str, prompt: str, system: str) -> dict:
        if "TARGET CHARACTERISTIC: бренд" in system and "Paroc" in row:
            return {"pattern": "Paroc", "value": "PAROC"}
        return answers(row, prompt, system, group=two_lines)

    llm = FakeLLM(parse_answer, by_system=True, researcher=found)
    result, _store = _parse(tmp_path, llm, max_search=1, frame=pl.DataFrame({COLUMN: rows}))
    assert len(llm.research_prompts) == 1  # друга група — уже понад ліміт
    assert result.research is not None and result.research.budget_hit
    assert result.frame["густина (кг/м³)"].to_list() == [110.0, 110.0, None]


def test_research_range_is_reasked_with_reason(tmp_path: Path) -> None:
    structured: list[str] = []

    def ranged(row: str, prompt: str, system: str) -> dict:
        if "RESEARCH NOTE" in prompt:
            structured.append(prompt)
            value = "110 кг/м³" if "NOT ACCEPTED" in prompt else "100–120 кг/м³"
            return answers(row, prompt, system, density=value)
        return answers(row, prompt, system)

    result, _store = _parse(tmp_path, FakeLLM(ranged, by_system=True, researcher=found))
    assert result.frame["густина (кг/м³)"].to_list() == [110.0, 110.0, None]
    first, second = structured
    assert "PRODUCT:\nIZOVAT Fasad 10" in first and "наприклад «35 кг/м³»" in first
    assert "«100–120 кг/м³»" in second


@pytest.mark.parametrize("proposed", ["10–12 кг/м³", "≈12 кг/м³", "12 г/см³"])
def test_research_measure_must_be_one_number_in_config_unit(tmp_path: Path, proposed: str) -> None:
    llm = FakeLLM(lambda r, p, s: answers(r, p, s, density=proposed), by_system=True, researcher=found)
    result, store = _parse(tmp_path, llm)
    assert result.frame["густина (кг/м³)"].to_list() == [None, None, None]
    entry = store.entry(group_id("IZOVAT Fasad 10"), "густина")
    assert entry is not None and entry["value"] == "" and proposed in entry["basis"]



def _hidden(sheet, column: int) -> bool:
    """Сусідні сховані колонки записуються одним діапазоном <col min max>: openpyxl тримає його під
    першою літерою, тож шукаємо діапазон, що містить колонку."""
    return any(d.hidden and d.min <= column <= d.max for d in sheet.column_dimensions.values())

def test_catalog_workbook_layout_and_group_edit_roundtrip(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(CONFIG, allow_unicode=True), encoding="utf-8")
    source = tmp_path / "raw.xlsx"
    write_table(pl.DataFrame({"id": [1, 2, 3], COLUMN: ROWS}), source)
    monkeypatch.chdir(tmp_path)
    args = ["pdv", "parse", "demo", "--config", str(config), "--file", str(source)]
    llm = FakeLLM(answers, by_system=True, researcher=found)
    monkeypatch.setattr(cli, "_llm", lambda command: llm)
    result = CliRunner().invoke(cli.app, [*args, "--research", "--max-search", "5"])
    assert result.exit_code == 0, result.output
    assert "Research: груп 2" in result.output and "запитів Google 1" in result.output
    assert lookup_mismatches(source) == []

    book = load_workbook(source)
    data = book["data"]
    header = [c.value for c in data[1]]
    density = header.index("густина (кг/м³)") + 1
    cell = data.cell(2, density)
    # Формула з Catalog (правка там одразу видна в Excel) …
    assert str(cell.value).startswith("=") and "Catalog!" in str(cell.value)
    assert cell.fill.fgColor.rgb.endswith("FFFF00")
    # … із записаним результатом: без Excel (pandas, Power Query, сам ADN) значення теж видно.
    assert load_workbook(source, data_only=True)["data"].cell(2, density).value == 110
    assert read_table(source)["густина (кг/м³)"].to_list() == [110.0, 110.0, None]
    for name in ("adn_key", "adn_group"):
        assert _hidden(data, header.index(name) + 1)

    catalog = book["Catalog"]
    names = [c.value for c in catalog[1]]
    # Довідник: рядок на групу, колонка на характеристику в порядку конфігу.
    assert names[:8] == [
        "товар",
        "рядків",
        "бренд",
        "густина (кг/м³)",
        "тип",
        "впевненість",
        "джерело",
        "приклад опису",
    ]
    for name in names[8:]:
        assert _hidden(catalog, names.index(name) + 1)
    assert catalog.protection.sheet
    at = {name: i + 1 for i, name in enumerate(names)}
    assert catalog.max_row == 3
    izovat, glass = 2, 3  # найбільша група першою
    assert catalog.cell(izovat, at["товар"]).value == "IZOVAT Fasad 10"
    assert catalog.cell(izovat, at["рядків"]).value == 2

    found_cell = catalog.cell(izovat, at["густина (кг/м³)"])  # значення Researcher: жовте, редагується
    assert found_cell.value == 110 and found_cell.protection.locked is False
    assert found_cell.fill.fgColor.rgb.endswith("FFFF00")
    assert "medium" in found_cell.comment.text and "сайт виробника" in found_cell.comment.text
    brand = catalog.cell(izovat, at["бренд"])  # визначено з тексту: сіре, лише перегляд
    assert brand.value == "IZOVAT" and brand.protection.locked is not False
    assert catalog.cell(izovat, at["впевненість"]).value == "medium"
    link = catalog.cell(izovat, at["джерело"])
    assert link.value == SOURCE.title and link.hyperlink.target == SOURCE.url
    assert SOURCE.url in link.comment.text
    empty = catalog.cell(glass, at["бренд"])  # відкрито, не шукали: порожня, можна вписати
    assert empty.value is None and empty.protection.locked is False
    assert empty.comment.text == research._NOT_SEARCHABLE
    assert catalog.cell(glass, at["тип"]).value == "GW"

    # Аналітик змінює значення групи й вписує значення для групи, яку не шукали.
    catalog.cell(izovat, at["густина (кг/м³)"]).value = 95
    catalog.cell(glass, at["густина (кг/м³)"]).value = 20
    catalog.cell(glass, at["тип"]).value = "SW"  # заблокована клітинка: не читається як правка
    book.save(source)
    monkeypatch.setattr(
        cli, "_llm", lambda command: FakeLLM(lambda *_: pytest.fail("LLM не потрібна"), by_system=True)
    )
    # Без --research: уже складені групи й правки з Catalog застосовуються без моделі.
    again = CliRunner().invoke(cli.app, [*args, "--max-calls", "0"])
    assert again.exit_code == 0, again.output
    assert "Правок аналітика з аркуша Catalog: 2" in again.output
    saved = ResearchStore(tmp_path / "data/output/demo/research.yml").load()
    assert saved.value(group_id("IZOVAT Fasad 10"), "густина") == "95 кг/м³"
    assert saved.entry(group_id("скловата без марки"), "густина")["origin"] == "analyst"
    assert saved.entry(group_id("скловата без марки"), "тип") is None
    assert lookup_mismatches(source) == []  # після правок аналітика формули й значення збігаються
    book = load_workbook(source)
    catalog = book["Catalog"]
    edited = catalog.cell(glass, at["густина (кг/м³)"])
    assert edited.value == 20 and edited.fill.fgColor.rgb.endswith("C6EFCE")  # правка аналітика — зелена
    assert catalog.cell(glass, at["тип"]).value == "GW"


def test_closed_field_gets_dropdown_on_its_catalog_column(tmp_path: Path) -> None:
    from adn.tables import write_research_workbook

    store = ResearchStore(None)
    gid = store.add_member("Alpha", "k1", "Плита Alpha", researchable=True, fields=["тип"])
    store.set(gid, "тип", "SW", basis="b", origin="model")
    report = research.ResearchReport(groups=1, group_rows={gid: 1}, open_fields={gid: ["тип"]})
    sheet = catalog_sheet(store, MarketConfig.model_validate(CONFIG).field_specs(), report)
    path = tmp_path / "book.xlsx"
    write_research_workbook(pl.DataFrame({"a": [1]}), path, catalog=sheet, cells=[])
    validations = load_workbook(path)["Catalog"].data_validations.dataValidation
    column = sheet.header.index("тип") + 1
    letter = "ABCDEFGHIJ"[column - 1]
    lists = [(v.formula1, str(v.sqref)) for v in validations if v.type == "list"]
    assert lists == [('"SW,GW"', f"{letter}2")]


def test_measure_column_in_catalog_takes_only_a_number(tmp_path: Path) -> None:
    """Звіт з Windows: «90-100» у клітинці виміру Excel приймав, і текст одразу йшов у дані (формула),
    а ADN відхиляв його лише наступним запуском. Тепер Excel сам не дає вписати не число."""
    from adn.tables import write_research_workbook

    store = ResearchStore(None)
    gid = store.add_member("Alpha", "k1", "Плита Alpha", researchable=True, fields=["густина"])
    store.set(gid, "густина", "110 кг/м³", basis="b", origin="model")
    report = research.ResearchReport(groups=1, group_rows={gid: 1}, open_fields={gid: ["густина"]})
    sheet = catalog_sheet(store, MarketConfig.model_validate(CONFIG).field_specs(), report)
    path = tmp_path / "book.xlsx"
    write_research_workbook(pl.DataFrame({"a": [1]}), path, catalog=sheet, cells=[])
    validations = load_workbook(path)["Catalog"].data_validations.dataValidation
    letter = "ABCDEFGHIJ"[sheet.header.index("густина (кг/м³)")]
    numbers = [v for v in validations if v.type == "decimal"]
    assert [str(v.sqref) for v in numbers] == [f"{letter}2"]  # лише видима колонка, не прихована adn:
    assert numbers[0].errorStyle in (None, "stop") and numbers[0].allow_blank  # очистити можна
    assert "числ" in numbers[0].error


def test_stale_catalog_is_not_read_as_analyst_edits() -> None:
    """Catalog старіший за research.yml (збій чи --fresh): незмінене ADN-значення — не правка."""
    specs = MarketConfig.model_validate(CONFIG).field_specs()
    old = ResearchStore(None)
    gid = old.add_member("Alpha", "k1", "Плита Alpha", researchable=True, fields=["бренд"])
    old.set(gid, "бренд", "Gamma", basis="b", origin="model")
    report = research.ResearchReport(groups=1, group_rows={gid: 1}, open_fields={gid: ["бренд", "тип"]})
    sheet = catalog_sheet(old, specs, report)
    rows = [{name: cell.value for name, cell in zip(sheet.header, line, strict=True)} for line in sheet.rows]
    assert rows[0][f"{WRITTEN_PREFIX}бренд"] == "Gamma" and rows[0][GROUP_COLUMN] == gid
    assert rows[0][OPEN_COLUMN] == "бренд|тип"

    fresh = ResearchStore(None)
    fresh.add_member("Alpha", "k1", "Плита Alpha", researchable=True, fields=["бренд"])
    fresh.set(gid, "бренд", "Delta", basis="b", origin="model")
    assert apply_catalog_edits(fresh, rows, specs) == 0
    assert fresh.entry(gid, "бренд")["origin"] == "model"

    rows[0]["бренд"] = "Omega"  # справжня правка аналітика
    assert apply_catalog_edits(fresh, rows, specs) == 1
    assert fresh.value(gid, "бренд") == "Omega"

    rows[0]["тип"] = "XX"  # закрите поле: значення поза переліком не береться
    rejected: list[str] = []
    assert apply_catalog_edits(fresh, rows, specs, rejected) == 0 and rejected == [f"{gid}|тип"]


def test_measure_cells_are_numbers_with_unit_from_hint() -> None:
    [spec] = MarketConfig.model_validate(
        {
            "name": "A",
            "description": "B",
            "fields": {"товщина": {"type": "measure", "hint": "в мм, «100 мм»"}},
        }
    ).field_specs()
    assert cell_of("100 мм", spec) == 100.0
    assert value_of_cell(120, spec) == "120 мм"
    assert value_of_cell("80,5", spec) == "80.5 мм"
    assert value_of_cell(None, spec) == ""
    [brand] = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"бренд": "марка"}}
    ).field_specs()
    assert value_of_cell(1001.0, brand) == "1001"


def test_old_research_file_asks_for_fresh(tmp_path: Path) -> None:
    path = tmp_path / "research.yml"
    path.write_text("abc123:\n  text: x\n  fields: {}\n", encoding="utf-8")
    with pytest.raises(Exception, match="--fresh"):
        ResearchStore(path).load()


# ── Похідні характеристики (`from`) ──────────────────────────────────────────

DERIVED = {
    "name": "A",
    "description": "B",
    "fields": {
        "розміри": "розміри виробу в мм через «x»",
        "товщина": {
            "type": "measure",
            "from": "розміри",
            "hint": "товщина в мм — найменший розмір, «100 мм»",
        },
    },
}


def derive_answers(row: str, prompt: str) -> dict:
    """Розміри — з тексту як є; товщина — найменше число кожного значення-джерела."""
    if "SOURCE VALUES" in prompt:
        items = []
        for item_id, value in _listed(prompt).items():
            items.append({"id": item_id, "value": f"{min(int(n) for n in value.split('x'))} мм"})
        return {"items": items}
    size = re.search(r"\d+x\d+x\d+", row)
    return (
        {"pattern": re.escape(size.group()), "value": size.group()}
        if size
        else {"pattern": "Плита", "value": None}
    )


def test_derived_field_is_decided_per_source_value_without_regex(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Плита 1200x600x50", "Рулон 50x1200x7000", "Плита 1200x600x50 ", "Плита"]})
    config = MarketConfig.model_validate(DERIVED)
    llm = FakeLLM(derive_answers)
    derived = DerivedStore(tmp_path / "derived.yml")
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    result = parse_fields(frame, COLUMN, config, llm, patterns, LoopOptions(), derived=derived)
    assert result.frame["товщина (мм)"].to_list() == [50.0, 50.0, 50.0, None]
    derive_calls = [p for p in llm.prompts if "SOURCE VALUES" in p]
    assert len(derive_calls) == 1  # обидва унікальні значення — одним викликом
    assert DerivedStore(derived.path).load().data["товщина"] == {
        "1200x600x50": "50 мм",
        "50x1200x7000": "50 мм",
    }
    stats = {s.name: s for s in result.stats}
    assert (stats["товщина"].filled, stats["товщина"].patterns) == (3, 2)

    again = parse_fields(
        frame,
        COLUMN,
        config,
        FakeLLM(
            lambda row, prompt: (
                pytest.fail("джерело вже відоме")
                if "SOURCE VALUES" in prompt
                else derive_answers(row, prompt)
            )
        ),
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(),
        derived=DerivedStore(derived.path).load(),
    )
    assert again.frame["товщина (мм)"].to_list() == [50.0, 50.0, 50.0, None]


def test_derived_value_in_wrong_format_is_reasked(tmp_path: Path) -> None:
    seen: list[str] = []

    def answer(row: str, prompt: str) -> dict:
        if "SOURCE VALUES" in prompt:
            seen.append(prompt)
            value = "50 мм" if "NOT ACCEPTED" in prompt else "50–60 мм"
            return {"items": [{"id": 1, "value": value}]}
        return derive_answers(row, prompt)

    result = parse_fields(
        pl.DataFrame({COLUMN: ["Плита 1200x600x50"]}),
        COLUMN,
        MarketConfig.model_validate(DERIVED),
        FakeLLM(answer),
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(),
    )
    assert result.frame["товщина (мм)"].to_list() == [50.0]
    assert len(seen) == 2 and "«50–60 мм»" in seen[1]


@pytest.mark.parametrize("source", ["нема", "товщина"])
def test_derived_field_needs_existing_plain_source(source: str) -> None:
    fields = {
        "розміри": "розміри",
        "товщина": {"type": "measure", "from": source, "hint": "в мм, «100 мм»"},
    }
    with pytest.raises(ValueError, match="from"):
        MarketConfig.model_validate({"name": "A", "description": "B", "fields": fields})


def test_review_command_stays_next_to_research() -> None:
    for source in ("pdv", "customs"):
        result = CliRunner().invoke(cli.app, [source, "review", "--help"])
        assert result.exit_code == 0, result.output


def test_search_queries_are_priced_separately_from_tokens() -> None:
    usage = Usage()
    usage.add(input_tokens=1_000_000, output_tokens=0)
    usage.add_searches(500)
    assert usage.cost(0.25, 1.5) == pytest.approx(0.25)  # ціни пошуку не задано — лише токени
    assert usage.cost(0.25, 1.5, 14) == pytest.approx(0.25 + 7.0)


def test_fresh_parse_recovers_from_old_research_file(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(CONFIG, allow_unicode=True), encoding="utf-8")
    source = tmp_path / "raw.xlsx"
    write_table(pl.DataFrame({"id": [1, 2, 3], COLUMN: ROWS}), source)
    monkeypatch.chdir(tmp_path)
    old = tmp_path / "data/output/demo/research.yml"
    old.parent.mkdir(parents=True)
    old.write_text("abc123:\n  text: x\n  fields: {}\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_llm", lambda command: FakeLLM(answers, by_system=True, researcher=found))
    args = ["pdv", "parse", "demo", "--config", str(config), "--file", str(source)]
    assert CliRunner().invoke(cli.app, args).exit_code == 1  # старий формат без --fresh — помилка
    result = CliRunner().invoke(cli.app, [*args, "--fresh"])
    assert result.exit_code == 0, result.output
    assert "groups" in yaml.safe_load(old.read_text(encoding="utf-8"))


def test_catalog_says_when_parse_did_not_settle_a_field_and_shows_full_example() -> None:
    specs = MarketConfig.model_validate(CONFIG).field_specs()
    store = ResearchStore(None)
    gid = store.add_member("Alpha", "k1", "Плита Alpha", researchable=True, fields=[])
    long = "Плити з пластмаси, непористі, неармовані " * 6 + "Торговельна марка: ALPHA"
    report = research.ResearchReport(
        groups=1,
        group_rows={gid: 1},
        open_fields={gid: ["бренд"]},
        examples={gid: long},
        unsettled={gid: {"бренд"}},
    )
    sheet = catalog_sheet(store, specs, report)
    [line] = sheet.rows
    cells = dict(zip(sheet.header, line, strict=True))
    assert cells["бренд"].note == research._UNSETTLED  # не «пошук не встановить»: parse не розібрав
    example = cells["приклад опису"]
    assert example.value.endswith("ALPHA") and "…" in example.value  # хвіст із маркою видно
    assert example.note == long


# ── Research — доповнення до review, лише на вимогу ──────────────────────────


def test_research_does_not_run_without_being_asked(tmp_path: Path) -> None:
    """Без research=True: жодного групування й пошуку, службових колонок і Catalog немає."""
    llm = FakeLLM(answers, by_system=True)  # researcher=None: пошук упав би
    result = parse_fields(
        pl.DataFrame({COLUMN: ROWS}),
        COLUMN,
        MarketConfig.model_validate(CONFIG),
        llm,
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(),
        research=ResearchStore(tmp_path / "research.yml").load(),
    )
    assert result.research is None and result.research_cells == []
    assert not any("ROWS TO GROUP" in prompt for prompt in llm.prompts)
    assert "adn_key" not in result.frame.columns and "adn_group" not in result.frame.columns
    assert not (tmp_path / "research.yml").exists()


def test_saved_groups_apply_without_research_and_without_model(tmp_path: Path) -> None:
    """Групи й значення з минулого research діють і без research=True — без викликів моделі."""
    _result, store = _parse(tmp_path, FakeLLM(answers, by_system=True, researcher=found))
    again = parse_fields(
        pl.DataFrame({COLUMN: ROWS}),
        COLUMN,
        MarketConfig.model_validate(CONFIG),
        FakeLLM(lambda *_: pytest.fail("LLM не потрібна"), by_system=True),
        ValuePatterns(tmp_path / "patterns.yml").load(),
        LoopOptions(),  # research вимкнено, ліміт викликів — типовий
        marks=RowMarks(tmp_path / "rows.yml").load(),
        research=ResearchStore(store.path).load(),
    )
    assert again.frame["густина (кг/м³)"].to_list() == [110.0, 110.0, None]
    assert again.research is not None and again.research.searched == 0


def test_row_waiting_for_review_is_left_to_the_analyst(tmp_path: Path) -> None:
    """Пропозиція моделі в pending.yml: ця характеристика рядка — для review, не для research.

    Модель «знає» густину першого опису, але в тексті її немає: шаблон відхилено, пропозиція йде
    на review. Research шукає лише для другого опису групи й не підставляє значення першому."""
    def guessing(row: str, prompt: str, system: str) -> dict:
        if "TARGET CHARACTERISTIC: густина" in system and row == ROWS[0]:
            return {"pattern": "Fasad", "value": "105 кг/м³"}  # числа немає в рядку — відмова
        return answers(row, prompt, system)

    pending = PendingStore(tmp_path / "pending.yml")
    llm = FakeLLM(guessing, by_system=True, researcher=found)
    result = parse_fields(
        pl.DataFrame({COLUMN: ROWS}),
        COLUMN,
        MarketConfig.model_validate(CONFIG),
        llm,
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(research=True, max_search=10, retries=0),
        marks=RowMarks(tmp_path / "rows.yml"),
        pending=pending,
        research=ResearchStore(tmp_path / "research.yml").load(),
    )
    assert pending.data["густина"][row_key(ROWS[0])]["value"] == "105 кг/м³"
    assert result.frame["густина (кг/м³)"].to_list() == [None, 110.0, None]
    [cells] = result.research_cells
    assert cells.rows.to_list() == [False, True, False]


def test_group_with_every_row_waiting_for_review_is_not_searched(tmp_path: Path) -> None:
    def guessing(row: str, prompt: str, system: str) -> dict:
        if "TARGET CHARACTERISTIC: густина" in system and "Izovat" in row:
            return {"pattern": "Fasad", "value": "105 кг/м³"}
        return answers(row, prompt, system)

    llm = FakeLLM(guessing, by_system=True, researcher=found)
    result = parse_fields(
        pl.DataFrame({COLUMN: ROWS}),
        COLUMN,
        MarketConfig.model_validate(CONFIG),
        llm,
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(research=True, max_search=10, retries=0),
        pending=PendingStore(None),
        research=ResearchStore(tmp_path / "research.yml").load(),
    )
    assert llm.research_prompts == []  # платний пошук не витрачено на те, що вирішує аналітик
    assert result.frame["густина (кг/м³)"].to_list() == [None, None, None]


def test_research_alone_does_not_ask_fields_again(tmp_path: Path) -> None:
    """max_calls=0 + research: групування (і пошук) без повторних питань про поля — для adn run,
    де аналітик уже відмовився від повтору parse."""
    first = parse_fields(
        pl.DataFrame({COLUMN: ROWS}),
        COLUMN,
        MarketConfig.model_validate(CONFIG),
        FakeLLM(answers, by_system=True),
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(),
        marks=RowMarks(tmp_path / "rows.yml"),
    )
    assert first.unfilled == 3 and first.research is None  # густини в описах немає

    def grouping_only(row: str, prompt: str, system: str) -> dict:
        assert "ROWS TO GROUP" in prompt, "поля не мають питатись повторно"
        return grouping(prompt)

    llm = FakeLLM(grouping_only, by_system=True)  # researcher=None: пошук упав би
    store = ResearchStore(tmp_path / "research.yml").load()
    grouped = parse_fields(
        pl.DataFrame({COLUMN: ROWS}),
        COLUMN,
        MarketConfig.model_validate(CONFIG),
        llm,
        ValuePatterns(tmp_path / "patterns.yml").load(),
        LoopOptions(max_calls=0, research=True, max_search=0),
        marks=RowMarks(tmp_path / "rows.yml").load(),
        research=store,
    )
    report = grouped.research
    assert report is not None and report.groups == 2 and report.searched == 0
    assert report.queued == 1  # IZOVAT можна шукати; скловата без марки — ні
    assert not report.budget_hit  # пошуку не просили — це не вичерпаний ліміт
    assert llm.research_prompts == [] and grouped.unfilled == 3


@pytest.mark.parametrize(
    ("field", "old", "new"),
    [
        ("клас", ["SW", "GW"], ["GW", "XPS"]),  # значення прибрали з переліку
        ("густина", "густина в кг/м³, «35 кг/м³»", "густина в г/см³, «0.035 г/см³»"),  # інша одиниця
    ],
)
def test_research_value_that_no_longer_fits_the_config_is_dropped(
    tmp_path: Path, field: str, old, new
) -> None:
    """Збережене припущення не потрапляє в таблицю, якщо конфіг його вже не допускає."""
    rows = ["Плита Izovat Fasad 10", "Плита Izovat Fasad 10 товщ."]

    def fields(spec) -> dict:
        if field == "клас":
            return {"клас": spec}
        return {"густина": {"type": "measure", "hint": spec}}

    store = ResearchStore(tmp_path / "research.yml")
    for row in rows:
        gid = store.add_member("IZOVAT Fasad 10", row_key(row), row, researchable=True, fields=[field])
    store.set(gid, field, "SW" if field == "клас" else "110 кг/м³", basis="", origin="analyst")
    store.save()

    def run(spec):
        return parse_fields(
            pl.DataFrame({COLUMN: rows}),
            COLUMN,
            MarketConfig.model_validate({"name": "A", "description": "B", "fields": fields(spec)}),
            FakeLLM(lambda row, prompt: {"pattern": "Плита", "value": None}),
            ValuePatterns(tmp_path / "patterns.yml").load(),
            LoopOptions(),
            research=ResearchStore(store.path).load(),
        )

    column = run(old).frame.columns[1]
    assert run(old).frame[column].to_list() != [None, None]  # за старим конфігом значення діє
    changed = run(new)
    assert changed.frame[changed.frame.columns[1]].to_list() == [None, None]
    assert changed.stats[0].dropped  # аналітик бачить, що прибрано
    assert ResearchStore(store.path).load().value(gid, field) is None  # група знову відкрита


def test_customs_split_rows_share_a_group_and_rows_out_of_scope_stay_out(
    tmp_path: Path, monkeypatch
) -> None:
    """Митні декларації: split → parse --research. Товари з різними артикулами — одна група;
    рядок include=false не групується й не отримує значення."""
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "c.yaml"
    config.write_text(yaml.safe_dump(CONFIG, allow_unicode=True), encoding="utf-8")
    rows = [
        "Плита Izovat Fasad 10 SW арт. 100234 - 10 М3; Плита Izovat Fasad 10 SW арт. 100777 - 12 М3",
        "Плита Izovat Fasad 10 SW арт. 555001 - 5 М3",
        "Вата скло GW без марки - 3 М3",
        "Послуги доставки - 1 ШТ",
    ]
    source = tmp_path / "d.xlsx"
    write_table(
        pl.DataFrame(
            {"CCD_SD_TXT": rows, "GRN": [100.0, 50.0, 30.0, 5.0], "include": [True, True, True, False]}
        ),
        source,
    )

    def split_llm(row: str, prompt: str) -> dict:
        items = [
            {"start": "Плита Izovat Fasad 10 SW арт. 100234", "quantity": 10, "unit": "м3", "target": True},
            {"start": "Плита Izovat Fasad 10 SW арт. 100777", "quantity": 12, "unit": "м3", "target": True},
        ]
        return {"items": items}

    def llm(command: str) -> FakeLLM:
        if command == "split":
            return FakeLLM(split_llm)
        return FakeLLM(answers, by_system=True, researcher=found)

    monkeypatch.setattr(cli, "_llm", llm)
    base = ["-c", str(config), "-f", str(source)]
    assert CliRunner().invoke(cli.app, ["customs", "split", "p", *base]).exit_code == 0
    parse = ["customs", "parse", "p", *base, "--research", "--max-search", "5"]
    result = CliRunner().invoke(cli.app, parse)
    assert result.exit_code == 0, result.output

    data = read_table(source)
    izovat = group_id("IZOVAT Fasad 10")
    assert data["adn_group"].to_list() == [izovat, izovat, izovat, group_id("скловата без марки"), None]
    assert data["густина (кг/м³)"].to_list() == [110, 110, 110, None, None]
    assert lookup_mismatches(source) == []
    catalog = load_workbook(source)["Catalog"]
    assert [[c.value for c in row][:2] for row in catalog.iter_rows(min_row=2)] == [
        ["IZOVAT Fasad 10", 3],
        ["скловата без марки", 1],
    ]


@pytest.mark.parametrize("typed", ["0,11 г/см³", "95-110", "≈100", "sw"])
def test_catalog_edit_that_is_not_one_number_in_config_unit_is_rejected(typed: str) -> None:
    """Інша одиниця, діапазон, наближення, текст — правка не береться, аналітик бачить, яку саме."""
    specs = MarketConfig.model_validate(CONFIG).field_specs()
    store = ResearchStore(None)
    gid = store.add_member("IZOVAT Fasad 10", "k1", ROWS[0], researchable=True, fields=["густина"])
    store.set(gid, "густина", "110 кг/м³", basis="", origin="model")
    rows = [{**_catalog_row(store, specs, gid), "густина (кг/м³)": typed}]
    rejected: list[str] = []
    assert apply_catalog_edits(store, rows, specs, rejected) == 0
    assert rejected == [f"{gid}|густина"] and store.value(gid, "густина") == "110 кг/м³"


@pytest.mark.parametrize(
    ("typed", "stored"), [(95, "95 кг/м³"), ("95,5", "95.5 кг/м³"), ("95 кг/м³", "95 кг/м³"), (None, "")]
)
def test_catalog_edit_accepted_forms(typed, stored: str) -> None:
    """Число, число з комою, число з одиницею конфігу; стерта клітинка — «значення немає» від аналітика."""
    specs = MarketConfig.model_validate(CONFIG).field_specs()
    store = ResearchStore(None)
    gid = store.add_member("IZOVAT Fasad 10", "k1", ROWS[0], researchable=True, fields=["густина"])
    store.set(gid, "густина", "110 кг/м³", basis="", origin="model")
    rows = [{**_catalog_row(store, specs, gid), "густина (кг/м³)": typed}]
    assert apply_catalog_edits(store, rows, specs) == 1
    entry = store.entry(gid, "густина")
    assert entry["value"] == stored and entry["origin"] == "analyst"


def _catalog_row(store: ResearchStore, specs, gid: str) -> dict[str, object]:
    """Рядок аркуша Catalog для групи, як його прочитає parse (до правки аналітика)."""
    report = research.ResearchReport(groups=1, group_rows={gid: 1}, open_fields={gid: ["густина"]})
    sheet = catalog_sheet(store, specs, report)
    [line] = sheet.rows
    return {name: cell.value for name, cell in zip(sheet.header, line, strict=True)}


def test_analyst_edit_does_not_keep_the_search_confidence_and_sources() -> None:
    """Звіт з Windows: правка аналітика зберігалась із впевненістю й джерелами пошуку — наче це знайшов
    ADN. Тепер упевненості й джерел у правки немає, а пояснення каже, що давав пошук."""
    specs = MarketConfig.model_validate(CONFIG).field_specs()
    store = ResearchStore(None)
    gid = store.add_member("IZOVAT Fasad 10", "k1", ROWS[0], researchable=True, fields=["густина"])
    store.set(gid, "густина", "110 кг/м³", basis="сайт виробника", origin="model", sources=[SOURCE],
              confidence="medium")
    rows = [{**_catalog_row(store, specs, gid), "густина (кг/м³)": 95}]
    assert apply_catalog_edits(store, rows, specs) == 1
    entry = store.entry(gid, "густина")
    assert entry["origin"] == "analyst" and entry["confidence"] == "" and entry["sources"] == []
    assert entry["basis"] == "пошук давав «110 кг/м³» (medium): сайт виробника"

    # Друга правка того ж значення: пояснення про пошук лишається, не «пошук давав 95».
    rows = [{**_catalog_row(store, specs, gid), "густина (кг/м³)": 90}]
    assert apply_catalog_edits(store, rows, specs) == 1
    assert store.entry(gid, "густина")["basis"] == "пошук давав «110 кг/м³» (medium): сайт виробника"


def test_analyst_value_for_a_group_search_did_not_fill_has_no_borrowed_basis() -> None:
    specs = MarketConfig.model_validate(CONFIG).field_specs()
    store = ResearchStore(None)
    gid = store.add_member("скловата", "k1", ROWS[0], researchable=True, fields=["густина"])
    store.set(gid, "густина", "", basis="не знайдено даних", origin="model", confidence="low")
    rows = [{**_catalog_row(store, specs, gid), "густина (кг/м³)": 20}]
    assert apply_catalog_edits(store, rows, specs) == 1
    entry = store.entry(gid, "густина")
    assert entry["value"] == "20 кг/м³" and entry["confidence"] == ""
    assert entry["basis"] == "пошук не знайшов: не знайдено даних"
