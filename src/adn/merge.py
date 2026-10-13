"""Зшити кілька виходів adn parse в один xlsx (result / unique / out_of_market)."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook

from adn.write import append_header

REQUIRED_SHEETS = ("result", "unique", "out_of_market")
SOURCE_COL = "_source_file"


class MergeError(ValueError):
    pass


@dataclass
class MergeSummary:
    output: Path
    files: int
    result_rows: int
    unique_rows: int
    dropped_groups: int


@dataclass
class _Sheet:
    headers: list[str]
    rows: list[list[Any]]


def _norm_header(h: Any) -> str:
    return "" if h is None else str(h).strip()


def _read_sheet(wb, name: str) -> _Sheet:
    if name not in wb.sheetnames:
        raise MergeError(f"немає аркуша {name}")
    it = wb[name].iter_rows(values_only=True)
    try:
        raw_headers = next(it)
    except StopIteration as e:
        raise MergeError(f"аркуш {name} порожній") from e
    headers = [_norm_header(h) for h in raw_headers]
    rows = [list(r) for r in it]
    return _Sheet(headers=headers, rows=rows)


def _header_key(headers: list[str], skip: set[str] | None = None) -> tuple[str, ...]:
    skip = skip or {SOURCE_COL}
    return tuple(h for h in headers if h and h not in skip)


def _col(headers: list[str], name: str) -> int | None:
    try:
        return headers.index(name)
    except ValueError:
        return None


def _cell(row: list, idx: int | None):
    if idx is None or idx < 0 or idx >= len(row):
        return None
    return row[idx]


def _summary_dropped_rows(rows: list[list]) -> list[list]:
    """Лише зведення причин; вибірку прикладів з кінця аркуша відкидаємо."""
    out = []
    for row in rows:
        first = row[0] if row else None
        if first in (None, "", "вибірка"):
            break
        out.append(row)
    return out


def _align_result_row(row: list, src_headers: list[str], dest_headers: list[str], source: str) -> list:
    pos = {h: i for i, h in enumerate(src_headers) if h}
    aligned = []
    for h in dest_headers:
        if h == SOURCE_COL:
            aligned.append(source)
        elif h in pos:
            aligned.append(_cell(row, pos[h]))
        else:
            aligned.append(None)
    return aligned


def merge_workbooks(paths: list[str | Path], output: str | Path) -> MergeSummary:
    files = [Path(p) for p in paths]
    if len(files) < 2:
        raise MergeError("потрібно щонайменше два файли для зшивання")
    for path in files:
        if path.suffix.lower() != ".xlsx":
            raise MergeError(f"потрібен файл .xlsx: {path}")
        if path.name.startswith("~$"):
            raise MergeError(f"тимчасовий файл Excel: {path.name}")
        if not path.exists():
            raise MergeError(f"немає файла: {path}")

    result_sheets: list[tuple[str, _Sheet]] = []
    unique_sheets: list[_Sheet] = []
    dropped_sheets: list[_Sheet] = []
    result_key = None
    unique_key = None

    for path in files:
        wb = load_workbook(path, read_only=True, data_only=True)
        try:
            missing = [s for s in REQUIRED_SHEETS if s not in wb.sheetnames]
            if missing:
                raise MergeError(f"{path.name}: немає аркушів {missing}, є {wb.sheetnames}")
            result = _read_sheet(wb, "result")
            unique = _read_sheet(wb, "unique")
            dropped = _read_sheet(wb, "out_of_market")
        finally:
            wb.close()

        rk = _header_key(result.headers)
        uk = _header_key(unique.headers)
        if result_key is None:
            result_key = rk
            unique_key = uk
        else:
            if rk != result_key:
                raise MergeError(
                    f"{path.name}: заголовки result не збігаються з першим файлом "
                    f"({list(rk)} ≠ {list(result_key)})"
                )
            if uk != unique_key:
                raise MergeError(
                    f"{path.name}: заголовки unique не збігаються з першим файлом"
                )
        result_sheets.append((path.name, result))
        unique_sheets.append(unique)
        dropped_sheets.append(dropped)

    first_result = result_sheets[0][1]
    result_headers = [h for h in first_result.headers if h != SOURCE_COL]
    if "_source_row" in result_headers:
        insert_at = result_headers.index("_source_row") + 1
    else:
        insert_at = 0
    result_headers = result_headers[:insert_at] + [SOURCE_COL] + result_headers[insert_at:]

    def result_iter():
        for source, sheet in result_sheets:
            for row in sheet.rows:
                if all(c is None or str(c).strip() == "" for c in row):
                    continue
                yield _align_result_row(row, sheet.headers, result_headers, source)

    unique_headers = list(unique_sheets[0].headers)
    unique_rows = _merge_unique(unique_sheets)
    dropped_headers = ["Причина", "Код (4)", "Рядків", "Приклад"]
    dropped_rows = _merge_dropped(dropped_sheets)

    out = Path(output)
    n_result = _write(out, result_headers, result_iter(), unique_headers, unique_rows, dropped_headers, dropped_rows)
    return MergeSummary(
        output=out,
        files=len(files),
        result_rows=n_result,
        unique_rows=len(unique_rows),
        dropped_groups=len(dropped_rows),
    )


def _as_int(v: Any) -> int:
    if v is None or v == "":
        return 0
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _merge_unique(sheets: list[_Sheet]) -> list[list]:
    headers = sheets[0].headers
    cluster_i = _col(headers, "_cluster")
    count_i = _col(headers, "Входжень")
    share_i = _col(headers, "Частка")
    cum_i = _col(headers, "Кум. частка")
    num_i = _col(headers, "#")
    repr_i = _col(headers, "Представник")

    grouped: dict[str, tuple[int, list]] = {}
    for sheet in sheets:
        pos = {h: i for i, h in enumerate(sheet.headers) if h}
        for row in sheet.rows:
            key = None
            if cluster_i is not None:
                raw_key = _cell(row, pos.get("_cluster"))
                if raw_key not in (None, ""):
                    key = str(raw_key)
            if key is None and repr_i is not None:
                raw_key = _cell(row, pos.get("Представник"))
                if raw_key not in (None, ""):
                    key = str(raw_key)
            if not key:
                continue
            count = _as_int(_cell(row, pos.get("Входжень")))
            aligned = [_cell(row, pos[h]) if h in pos else None for h in headers]
            if key not in grouped:
                grouped[key] = (count, aligned)
            else:
                prev_count, prev_row = grouped[key]
                winner = aligned if count > prev_count else prev_row
                if count_i is not None:
                    winner = list(winner)
                    winner[count_i] = prev_count + count
                grouped[key] = (prev_count + count, winner)

    total = sum(c for c, _ in grouped.values())
    ranked = sorted(grouped.values(), key=lambda x: x[0], reverse=True)
    rows = []
    run = 0
    for i, (count, row) in enumerate(ranked, start=1):
        row = list(row)
        run += count
        if num_i is not None:
            row[num_i] = i
        if count_i is not None:
            row[count_i] = count
        if share_i is not None:
            row[share_i] = round(count / total, 6) if total else 0
        if cum_i is not None:
            row[cum_i] = round(run / total, 6) if total else 0
        rows.append(row)
    return rows


def _merge_dropped(sheets: list[_Sheet]) -> list[list]:
    acc: dict[tuple[str, str], list] = {}
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for sheet in sheets:
        pos = {h: i for i, h in enumerate(sheet.headers) if h}
        reason_i = pos.get("Причина", 0)
        code_i = pos.get("Код (4)", 1)
        n_i = pos.get("Рядків", 2)
        ex_i = pos.get("Приклад", 3)
        for row in _summary_dropped_rows(sheet.rows):
            reason = str(_cell(row, reason_i) or "")
            code = str(_cell(row, code_i) or "")
            key = (reason, code)
            n = _as_int(_cell(row, n_i))
            counts[key] += n
            if key not in acc:
                acc[key] = [reason, code, n, _cell(row, ex_i)]
            else:
                acc[key][2] = counts[key]
    ranked = sorted(acc.values(), key=lambda r: _as_int(r[2]), reverse=True)
    return ranked


def _write(
    path: Path,
    result_headers: list[str],
    result_rows,
    unique_headers: list[str],
    unique_rows: list[list],
    dropped_headers: list[str],
    dropped_rows: list[list],
) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("result")
    append_header(ws, result_headers, "result")
    n = 0
    for row in result_rows:
        ws.append(list(row))
        n += 1
    u = wb.create_sheet("unique")
    append_header(u, unique_headers, "unique")
    for row in unique_rows:
        u.append(list(row))
    d = wb.create_sheet("out_of_market")
    d.append(dropped_headers)
    for row in dropped_rows:
        d.append(list(row))
    wb.save(path)
    return n
