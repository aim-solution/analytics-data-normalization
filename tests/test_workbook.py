"""Книга з research: формули з Catalog із уже порахованим значенням (видно й без Excel)."""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

import polars as pl
import pytest
from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string

from adn.tables import CatalogCell, CatalogSheet, CellState, LookupCells, read_table, write_research_workbook

KEY = "adn_group"


def _catalog(rows: list[tuple[str, object]]) -> CatalogSheet:
    """Catalog: група → значення «густина (кг/м³)»; службові колонки — як у ADN."""
    header = ["товар", "густина (кг/м³)", "adn_group"]
    lines = [
        [CatalogCell(f"товар {gid}"), CatalogCell(value, CellState.RESEARCH), CatalogCell(gid)]
        for gid, value in rows
    ]
    return CatalogSheet(
        header=header, rows=lines, key=KEY, fields={"густина": "густина (кг/м³)"}, hidden=[KEY]
    )


def _write(tmp_path: Path, data: pl.DataFrame, catalog: CatalogSheet, mask: list[bool]) -> Path:
    path = tmp_path / "book.xlsx"
    cells = [LookupCells("густина (кг/м³)", "густина", pl.Series(mask))]
    write_research_workbook(data, path, catalog=catalog, cells=cells, hidden_columns=(KEY,))
    return path


def _evaluate(path: Path, sheet: str, cell: str) -> object:
    """Мінімальний обчислювач нашої формули INDEX/MATCH (Excel під рукою немає): за ключем рядка
    знаходить рядок групи в Catalog і бере значення з колонки характеристики."""
    book = load_workbook(path)
    formula = str(book[sheet][cell].value)
    span = r"Catalog!\$([A-Z]+)\$\d+:\$[A-Z]+\$\d+"
    found = re.search(rf"INDEX\({span},MATCH\(\$([A-Z]+)(\d+),{span},0\)\)", formula)
    assert found, formula
    value_col, key_col, key_row, match_col = found.groups()
    key = book[sheet][f"{key_col}{key_row}"].value
    catalog = book["Catalog"]
    for row in range(2, catalog.max_row + 1):
        if catalog.cell(row, column_index_from_string(match_col)).value == key:
            result = catalog.cell(row, column_index_from_string(value_col)).value
            return "" if result is None else result
    return ""


def test_research_cell_is_a_formula_with_its_value_already_computed(tmp_path: Path) -> None:
    data = pl.DataFrame(
        {"опис": ["a", "b", "c"], "густина (кг/м³)": [110.0, 110.0, None], KEY: ["g1", "g1", "g2"]}
    )
    path = _write(tmp_path, data, _catalog([("g1", 110), ("g2", None)]), [True, True, False])

    sheet = load_workbook(path)["data"]
    assert str(sheet["B2"].value).startswith("=") and "Catalog!" in str(sheet["B2"].value)
    assert sheet["B2"].fill.fgColor.rgb.endswith("FFFF00")
    assert sheet["B4"].value is None  # не з research — звичайна порожня клітинка
    # Без Excel (pandas, Power Query, сам ADN) видно значення, а не порожнечу.
    assert read_table(path)["густина (кг/м³)"].to_list() == [110, 110, None]
    assert [c.value for c in load_workbook(path, data_only=True)["data"]["B"][1:]] == [110, 110, None]


def test_formula_points_at_its_group_row_and_field_column(tmp_path: Path) -> None:
    """Групи в Catalog — в іншому порядку, ніж рядки даних: формула шукає за ключем, не за позицією."""
    data = pl.DataFrame(
        {"опис": ["a", "b", "c"], "густина (кг/м³)": [35.0, 110.0, 35.0], KEY: ["g2", "g1", "g2"]}
    )
    path = _write(tmp_path, data, _catalog([("g1", 110), ("g2", 35)]), [True, True, True])
    assert [_evaluate(path, "data", f"B{row}") for row in (2, 3, 4)] == [35, 110, 35]


def test_analyst_edit_in_catalog_is_what_the_formula_now_gives(tmp_path: Path) -> None:
    data = pl.DataFrame({"опис": ["a", "b"], "густина (кг/м³)": [110.0, 110.0], KEY: ["g1", "g1"]})
    path = _write(tmp_path, data, _catalog([("g1", 110)]), [True, True])
    book = load_workbook(path)
    book["Catalog"]["B2"] = 95  # правка аналітика
    book.save(path)
    assert [_evaluate(path, "data", f"B{row}") for row in (2, 3)] == [95, 95]


def test_text_that_looks_like_a_formula_or_link_stays_text(tmp_path: Path) -> None:
    """Опис із «=», «+», «@» чи адресою — дані, а не формула чи гіперпосилання."""
    texts = ["=SUM(A1:A9)", "+380 44 000 00 00", "@ADN", "http://example.com/a", "-5 мм"]
    data = pl.DataFrame({"опис": texts, "густина (кг/м³)": [None] * 5, KEY: [None] * 5})
    path = _write(tmp_path, data, _catalog([]), [False] * 5)
    sheet = load_workbook(path)["data"]
    assert [sheet.cell(row, 1).value for row in range(2, 7)] == texts
    assert all(sheet.cell(row, 1).data_type == "s" for row in range(2, 7))
    assert sheet["A5"].hyperlink is None


def test_dates_numbers_booleans_and_gaps_survive(tmp_path: Path) -> None:
    data = pl.DataFrame(
        {
            "дата": [dt.date(2025, 1, 31), None],
            "час": [dt.datetime(2025, 1, 31, 12, 30), None],
            "сума": [1234.5, float("nan")],
            "к-сть": [3, None],
            "include": [True, False],
            "густина (кг/м³)": [None, None],
            KEY: [None, None],
        }
    )
    path = _write(tmp_path, data, _catalog([]), [False, False])
    back = read_table(path)
    assert back["дата"].to_list()[0] in (dt.date(2025, 1, 31), dt.datetime(2025, 1, 31))
    assert back["час"].to_list()[0] == dt.datetime(2025, 1, 31, 12, 30)
    assert back["сума"].to_list() == [1234.5, None]  # NaN — порожня клітинка, не помилка Excel
    assert back["к-сть"].to_list() == [3, None]
    assert back["include"].to_list() == [True, False]


def test_illegal_control_characters_are_removed(tmp_path: Path) -> None:
    data = pl.DataFrame({"опис": ["пли\x07та\x00"], "густина (кг/м³)": [None], KEY: [None]})
    path = _write(tmp_path, data, _catalog([]), [False])
    assert read_table(path)["опис"].to_list() == ["плита"]


@pytest.mark.parametrize("rows", [0, 3])
def test_catalog_sheet_keeps_protection_hidden_keys_and_editable_cells(tmp_path: Path, rows: int) -> None:
    data = pl.DataFrame({"опис": ["a"] * rows, "густина (кг/м³)": [None] * rows, KEY: ["g1"] * rows})
    path = _write(tmp_path, data, _catalog([("g1", None)]), [False] * rows)
    book = load_workbook(path)
    catalog = book["Catalog"]
    assert catalog.protection.sheet
    assert catalog.column_dimensions["C"].hidden and book["data"].column_dimensions["C"].hidden
    assert catalog["B2"].protection.locked is False  # клітинка характеристики — для правок
    assert catalog["A2"].protection.locked is not False  # назва групи — захищена


def test_cleared_catalog_value_leaves_an_empty_cell_and_the_column_numeric(tmp_path: Path) -> None:
    """Аналітик очистив значення групи: Excel записує формулі «""». Колонка лишається числовою,
    клітинка — порожньою (не «0» і не текст)."""
    data = pl.DataFrame({"опис": ["a", "b"], "густина (кг/м³)": [None, 35.0], KEY: ["g1", "g2"]})
    path = _write(tmp_path, data, _catalog([("g1", None), ("g2", 35)]), [True, True])
    column = read_table(path)["густина (кг/м³)"]
    assert column.dtype.is_numeric() and column.to_list() == [None, 35]
    assert _evaluate(path, "data", "B2") == ""
