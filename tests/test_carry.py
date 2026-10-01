"""Оригінальні колонки сирого файла доїжджають у здачу без розбору з опису."""
import openpyxl

from normalizer.ingest import read_rows
from normalizer.output import write


def test_ingest_keeps_listed_original_columns(tmp_path):
    book = tmp_path / "raw.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Номенклатура", "Код", "Ціна"])
    ws.append(["профіль 1", "7216", 230.5])
    wb.save(book)
    rows = read_rows(str(book), {
        "columns": {"description": "Номенклатура", "hs_code": "Код"},
        "carry_columns": ["Ціна"],
    })
    assert rows[0]["description"] == "профіль 1"
    assert rows[0]["Ціна"] == 230.5


def test_delivery_appends_carry_columns_after_parsed_face(tmp_path):
    dest = tmp_path / "out.xlsx"
    schema = {
        "columns": ["Type"],
        "audit_columns": ["_ok"],
        "review_columns": ["_ok"],
    }
    write(str(dest), schema, [{"Type": "Профіль", "Ціна": 10}], [], [], {},
          carry_columns=["Ціна"])
    wb = openpyxl.load_workbook(dest, read_only=True, data_only=True)
    rows = list(wb["normalized"].iter_rows(values_only=True))
    wb.close()
    assert rows[0] == ("Type", "Ціна")
    assert rows[1] == ("Профіль", 10)


def test_carry_does_not_replace_a_parsed_column(tmp_path):
    dest = tmp_path / "out.xlsx"
    schema = {
        "columns": ["Type"],
        "audit_columns": ["_ok"],
        "review_columns": ["_ok"],
    }
    write(str(dest), schema, [{"Type": "Профіль"}], [], [], {},
          carry_columns=["Type"])
    wb = openpyxl.load_workbook(dest, read_only=True, data_only=True)
    header = next(wb["normalized"].iter_rows(values_only=True))
    wb.close()
    assert header == ("Type",)
