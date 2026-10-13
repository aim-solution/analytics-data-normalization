"""Тести зшивання виходів adn parse (adn merge / adn glue)."""
from pathlib import Path

from openpyxl import Workbook, load_workbook
from typer.testing import CliRunner

from adn.cli import app
from adn.merge import MergeError, merge_workbooks

runner = CliRunner()


def _write_parse_xlsx(
    path: Path,
    *,
    result_rows: list[list],
    unique_rows: list[list],
    dropped_rows: list[list],
    result_headers: list[str] | None = None,
    unique_headers: list[str] | None = None,
) -> Path:
    result_headers = result_headers or [
        "_source_row", "Код УКТЗЕД", "Дата виписки", "Опис", "ТМ", "_check",
    ]
    unique_headers = unique_headers or [
        "#", "Входжень", "Частка", "Кум. частка", "Представник", "ТМ", "_src:ТМ", "_check", "_cluster",
    ]
    dropped_headers = ["Причина", "Код (4)", "Рядків", "Приклад"]
    wb = Workbook()
    ws = wb.active
    ws.title = "result"
    ws.append(result_headers)
    for row in result_rows:
        ws.append(row)
    u = wb.create_sheet("unique")
    u.append(unique_headers)
    for row in unique_rows:
        u.append(row)
    d = wb.create_sheet("out_of_market")
    d.append(dropped_headers)
    for row in dropped_rows:
        d.append(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def test_merge_concat_result_and_sum_clusters(tmp_path):
    a = _write_parse_xlsx(
        tmp_path / "a.xlsx",
        result_rows=[
            [2, "230910", "2024-01-01", "Корм Farmina 10 кг", "Фармина", None],
            [3, "230910", "2024-01-02", "Корм Farmina 12 кг", "Фармина", None],
        ],
        unique_rows=[
            [1, 2, 1.0, 1.0, "Корм Farmina # кг", "Фармина", "keyword", None, "cl-farmina"],
        ],
        dropped_rows=[
            ["немає ключового слова ринку", "1101", 4, "Борошно"],
            ["", "", "", ""],
            ["вибірка", "рядок", "код", "опис"],
            ["немає ключового слова ринку", 5, "1101", "Борошно пшеничне"],
        ],
    )
    b = _write_parse_xlsx(
        tmp_path / "b.xlsx",
        result_rows=[
            [2, "230910", "2024-02-01", "Корм Farmina 8 кг", "Фармина", None],
            [3, "230910", "2024-02-02", "AnimAll пауч 0.1 кг", "AnimAll", None],
        ],
        unique_rows=[
            [1, 1, 0.5, 0.5, "Корм Farmina # кг", "Фармина", "keyword", None, "cl-farmina"],
            [2, 1, 0.5, 1.0, "AnimAll пауч # кг", "AnimAll", "keyword", None, "cl-animall"],
        ],
        dropped_rows=[
            ["немає ключового слова ринку", "1101", 2, "Борошно"],
            ["HS 3307 поза списком", "3307", 1, "Наповнювач"],
        ],
    )
    out = tmp_path / "merged.xlsx"
    summary = merge_workbooks([a, b], out)
    assert summary.result_rows == 4
    assert summary.unique_rows == 2
    assert summary.dropped_groups == 2
    assert out.exists()

    wb = load_workbook(out, read_only=True, data_only=True)
    assert set(wb.sheetnames) == {"result", "unique", "out_of_market"}
    result = list(wb["result"].iter_rows(values_only=True))
    headers = list(result[0])
    assert "_source_file" in headers
    src_i = headers.index("_source_file")
    sources = {r[src_i] for r in result[1:]}
    assert sources == {"a.xlsx", "b.xlsx"}
    assert len(result) == 5

    unique = list(wb["unique"].iter_rows(values_only=True))
    uhdr = list(unique[0])
    count_i = uhdr.index("Входжень")
    cluster_i = uhdr.index("_cluster")
    by_cl = {r[cluster_i]: r[count_i] for r in unique[1:]}
    assert by_cl["cl-farmina"] == 3
    assert by_cl["cl-animall"] == 1
    share_i = uhdr.index("Частка")
    farmina = next(r for r in unique[1:] if r[cluster_i] == "cl-farmina")
    assert farmina[share_i] == 0.75

    dropped = list(wb["out_of_market"].iter_rows(values_only=True))
    drows = dropped[1:]
    by_reason = {(r[0], str(r[1])): r[2] for r in drows}
    assert by_reason[("немає ключового слова ринку", "1101")] == 6
    assert by_reason[("HS 3307 поза списком", "3307")] == 1
    wb.close()


def test_merge_incompatible_headers(tmp_path):
    a = _write_parse_xlsx(
        tmp_path / "a.xlsx",
        result_rows=[[2, "230910", "2024-01-01", "Корм", "Фармина", None]],
        unique_rows=[[1, 1, 1.0, 1.0, "Корм", "Фармина", "keyword", None, "cl-1"]],
        dropped_rows=[],
    )
    b = _write_parse_xlsx(
        tmp_path / "b.xlsx",
        result_headers=["_source_row", "Код УКТЗЕД", "Опис", "Shape", "_check"],
        result_rows=[[2, "7216", "U-профіль", "U", None]],
        unique_headers=["#", "Входжень", "Представник", "Shape", "_cluster"],
        unique_rows=[[1, 1, "U-профіль", "U", "cl-u"]],
        dropped_rows=[],
    )
    try:
        merge_workbooks([a, b], tmp_path / "x.xlsx")
        raise AssertionError("очікувалась MergeError")
    except MergeError as e:
        assert "заголовки result" in str(e)


def test_cli_merge_and_glue_alias(tmp_path):
    a = _write_parse_xlsx(
        tmp_path / "p1.xlsx",
        result_rows=[[2, "230910", "2024-01-01", "Корм A", "A", None]],
        unique_rows=[[1, 1, 1.0, 1.0, "Корм A", "A", "keyword", None, "cl-a"]],
        dropped_rows=[],
    )
    b = _write_parse_xlsx(
        tmp_path / "p2.xlsx",
        result_rows=[[2, "230910", "2024-01-02", "Корм B", "B", None]],
        unique_rows=[[1, 1, 1.0, 1.0, "Корм B", "B", "keyword", None, "cl-b"]],
        dropped_rows=[],
    )
    out = tmp_path / "out.xlsx"
    res = runner.invoke(app, ["merge", str(a), str(b), "-o", str(out)])
    assert res.exit_code == 0, res.stdout
    assert out.exists()
    assert "Зшито 2 файли" in res.stdout

    out2 = tmp_path / "out2.xlsx"
    res2 = runner.invoke(app, ["glue", str(a), str(b), "-o", str(out2)])
    assert res2.exit_code == 0, res2.stdout
    assert out2.exists()


def test_merge_empty_result_second_file(tmp_path):
    a = _write_parse_xlsx(
        tmp_path / "a.xlsx",
        result_rows=[[2, "7216", "2024-01-01", "U-профіль", "U", None]],
        unique_rows=[[1, 1, 1.0, 1.0, "U-профіль", "U", "keyword", None, "cl-u"]],
        dropped_rows=[["немає ключового слова ринку", "7308", 10, "Арматура"]],
    )
    b = _write_parse_xlsx(
        tmp_path / "b.xlsx",
        result_rows=[],
        unique_rows=[],
        dropped_rows=[["немає ключового слова ринку", "7308", 20, "Арматура"]],
    )
    out = tmp_path / "merged.xlsx"
    summary = merge_workbooks([a, b], out)
    assert summary.result_rows == 1
    assert summary.unique_rows == 1
    assert summary.dropped_groups == 1
    wb = load_workbook(out, read_only=True, data_only=True)
    dropped = list(wb["out_of_market"].iter_rows(values_only=True))
    assert dropped[1][2] == 30
    wb.close()


def test_cli_merge_requires_two_files(tmp_path):
    a = _write_parse_xlsx(
        tmp_path / "only.xlsx",
        result_rows=[[2, "230910", "2024-01-01", "Корм", "A", None]],
        unique_rows=[[1, 1, 1.0, 1.0, "Корм", "A", "keyword", None, "cl-a"]],
        dropped_rows=[],
    )
    res = runner.invoke(app, ["merge", str(a), "-o", str(tmp_path / "x.xlsx")])
    assert res.exit_code != 0
    assert "щонайменше два файли" in res.stdout


def test_help_shows_merge():
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    assert "merge" in res.stdout
    res2 = runner.invoke(app, ["merge", "--help"])
    assert res2.exit_code == 0
    assert "--output" in res2.stdout
