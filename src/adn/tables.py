"""Читання (Polars + calamine) і запис (openpyxl, потоково) xlsx-таблиць."""

from __future__ import annotations

import logging
import os
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import polars as pl
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill, Protection
from openpyxl.utils import get_column_letter
from openpyxl.workbook.properties import CalcProperties
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.protection import SheetProtection
from rapidfuzz import fuzz, process

logging.getLogger("fastexcel").setLevel(logging.ERROR)

SUPPORTED_SUFFIXES = {".xlsx", ".xlsm"}
# Керівні символи, які Excel не приймає (див. openpyxl.cell.cell.ILLEGAL_CHARACTERS_RE).
_ILLEGAL_XML_CHARS = r"[\x00-\x08\x0B\x0C\x0E-\x1F]"
_MAX_CELL_CHARS = 32_767


class TableError(ValueError):
    """Проблема з вхідним файлом або колонкою."""


# Клітинка даних, яку книга тягне формулою з аркуша Catalog (INDEX/MATCH за «ключ|характеристика»).
HIGHLIGHT = PatternFill(fill_type="solid", start_color="FFFF00", end_color="FFFF00")
UNLOCKED = Protection(locked=False)
WRAP = Alignment(wrap_text=True, vertical="top")


@dataclass(frozen=True)
class LookupCells:
    column: str  # колонка даних
    field: str  # характеристика: у Catalog ключ рядка «ключ|характеристика»
    rows: pl.Series  # маска рядків файлу, де клітинка береться з Catalog


def read_table(path: Path, sheet: str | None = None) -> pl.DataFrame:
    if not path.is_file():
        raise TableError(f"Файл не знайдено: {path}")
    if path.suffix.lower() not in SUPPORTED_SUFFIXES:
        raise TableError(f"Підтримується лише xlsx/xlsm, отримано {path.suffix or 'без розширення'}")
    try:
        frame = pl.read_excel(path, sheet_name=sheet) if sheet else pl.read_excel(path, sheet_id=1)
    except Exception as exc:  # fastexcel кидає власні типи помилок
        raise TableError(f"Не вдалося прочитати {path.name}: {exc}") from exc
    if frame.width == 0:
        raise TableError(f"{path.name}: аркуш порожній")
    return frame


def sheet_names(path: Path) -> list[str]:
    """Аркуші книги (без читання даних). Запис на місці зберігає лише один аркуш."""
    import fastexcel

    try:
        return list(fastexcel.read_excel(path).sheet_names)
    except Exception as exc:  # fastexcel кидає власні типи помилок
        raise TableError(f"Не вдалося прочитати {path.name}: {exc}") from exc


def resolve_column(frame: pl.DataFrame, wanted: str) -> str:
    """Точна назва колонки; допускає розбіжність регістру й зайві пробіли."""
    if wanted in frame.columns:
        return wanted
    norm = " ".join(wanted.split()).casefold()
    for name in frame.columns:
        if " ".join(name.split()).casefold() == norm:
            return name
    close = [m[0] for m in process.extract(wanted, frame.columns, scorer=fuzz.WRatio, limit=3)]
    raise TableError(f"Колонку {wanted!r} не знайдено. Схожі: {', '.join(map(repr, close))}.")


def write_table(frame: pl.DataFrame, path: Path, *, sheet_name: str = "data") -> None:
    """Потоковий запис (write-only openpyxl) з атомарною заміною файлу."""
    path.parent.mkdir(parents=True, exist_ok=True)
    safe = _sanitize_strings(frame)

    workbook = Workbook(write_only=True)
    sheet = _new_sheet(workbook, sheet_name, safe.columns, safe.width)
    for row in safe.iter_rows():
        sheet.append(row)
    _save(workbook, path)


@dataclass(frozen=True)
class CatalogSheet:
    """Аркуш Catalog: заголовок, рядки і як його показати аналітикові.

    Редагується лише колонка `editable` (решта захищена; захист без пароля — від випадкових змін).
    `hidden` — технічні колонки. `choices` — допустимі значення закритих характеристик: випадний список
    у клітинках `editable` рядків цієї характеристики (рядки однієї характеристики — поспіль)."""

    header: Sequence[str]
    rows: Sequence[Sequence[object]]
    hidden: Sequence[str] = ()
    editable: str = ""
    lookup: str = "lookup"  # колонка «ключ|характеристика», яку шукає формула аркуша даних
    field_column: str = ""
    choices: dict[str, Sequence[str]] = field(default_factory=dict)
    widths: dict[str, float] = field(default_factory=dict)
    wrap: Sequence[str] = ()


EDITABLE = PatternFill(fill_type="solid", start_color="FFF2CC", end_color="FFF2CC")
_LIST_LIMIT = 255  # Excel: формула списку валідації — до 255 символів


def write_research_workbook(
    data: pl.DataFrame,
    path: Path,
    *,
    catalog: CatalogSheet,
    cells: Sequence[LookupCells],
    key_column: str,
    hidden_columns: Sequence[str] = (),
    sheet_name: str = "data",
    catalog_sheet: str = "Catalog",
) -> None:
    """Книга: аркуш даних + аркуш Catalog. Клітинки research — формули з жовтим підсвічуванням.

    Формула читає значення з Catalog за ключем рядка (колонка `key_column`) і характеристикою, тож
    правка в Catalog одразу видна в робочому аркуші. Значення формул не кешуються: книга
    перераховується під час відкриття (fullCalcOnLoad)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    safe = _sanitize_strings(data)
    workbook = Workbook(write_only=True)
    workbook.calculation = CalcProperties(fullCalcOnLoad=True)
    hidden = [safe.columns.index(name) for name in hidden_columns if name in safe.columns]
    sheet = _new_sheet(workbook, sheet_name, safe.columns, safe.width, hidden=hidden)

    key_letter = get_column_letter(safe.columns.index(key_column) + 1) if key_column in safe.columns else None
    lookups = {cell.column: (cell, cell.rows.to_list()) for cell in cells}
    catalog_key = get_column_letter(list(catalog.header).index(catalog.lookup) + 1)
    catalog_value = get_column_letter(list(catalog.header).index(catalog.editable) + 1)
    for position, row in enumerate(safe.iter_rows(), start=2):
        out: list[object] = []
        for name, value in zip(safe.columns, row, strict=True):
            found = lookups.get(name)
            if found is None or key_letter is None or not found[1][position - 2]:
                out.append(value)
                continue
            formula = _lookup_formula(
                catalog_sheet, catalog_key, catalog_value, key_letter, position, found[0].field
            )
            cell = WriteOnlyCell(sheet, value=formula)
            cell.fill = HIGHLIGHT
            out.append(cell)
        sheet.append(out)

    _write_catalog(workbook, catalog_sheet, catalog)
    _save(workbook, path)


def _write_catalog(workbook: Workbook, title: str, spec: CatalogSheet) -> None:
    header = list(spec.header)
    sheet = workbook.create_sheet(title=title)
    # Write-only: розміри колонок, закріплення, фільтр і захист — до першого рядка.
    for position, name in enumerate(header, start=1):
        dimension = sheet.column_dimensions[get_column_letter(position)]
        if name in spec.widths:
            dimension.width = spec.widths[name]
        if name in spec.hidden:
            dimension.hidden = True
    sheet.freeze_panes = "C2"
    last = get_column_letter(len(header))
    sheet.auto_filter.ref = f"A1:{last}{max(len(spec.rows) + 1, 1)}"
    # Захищено все, крім колонки значень; сортувати й фільтрувати можна й на захищеному аркуші.
    sheet.protection = SheetProtection(
        sheet=True, autoFilter=False, sort=False, formatColumns=False, formatRows=False
    )
    editable = header.index(spec.editable) if spec.editable in header else -1
    wrap = {header.index(name) for name in spec.wrap if name in header}
    field_at = header.index(spec.field_column) if spec.field_column in header else -1
    _add_choices(sheet, spec, editable, field_at)

    sheet.append(_header_cells(sheet, header))
    for line in spec.rows:
        out: list[object] = []
        for position, value in enumerate(line):
            cell = WriteOnlyCell(sheet, value=_clean(value))
            if position == editable:
                cell.protection = UNLOCKED
                cell.fill = EDITABLE
            if position in wrap:
                cell.alignment = WRAP
            out.append(cell)
        sheet.append(out)


def _add_choices(sheet, spec: CatalogSheet, editable: int, field_at: int) -> None:
    """Випадний список значень для рядків закритої характеристики (вони йдуть поспіль)."""
    if editable < 0 or field_at < 0 or not spec.choices:
        return
    column = get_column_letter(editable + 1)
    spans: dict[str, list[int]] = {}
    for number, line in enumerate(spec.rows, start=2):
        spans.setdefault(str(line[field_at]), []).append(number)
    for name, numbers in spans.items():
        allowed = spec.choices.get(name)
        listed = ",".join(allowed or ())
        if not allowed or any("," in value or '"' in value for value in allowed) or len(listed) > _LIST_LIMIT:
            continue
        # Попередження, не заборона: аналітик може свідомо вписати кілька значень через «; ».
        validation = DataValidation(
            type="list", formula1=f'"{listed}"', allow_blank=True, errorStyle="warning"
        )
        validation.add(f"{column}{min(numbers)}:{column}{max(numbers)}")
        sheet.data_validations.append(validation)  # write-only: без add_data_validation


def _lookup_formula(sheet: str, key_col: str, value_col: str, data_key: str, row: int, field: str) -> str:
    quoted = field.replace('"', '""')
    found = (
        f"INDEX({sheet}!${value_col}:${value_col},"
        f'MATCH(${data_key}{row}&"|{quoted}",{sheet}!${key_col}:${key_col},0))'
    )
    # INDEX порожньої клітинки дає 0: стерте в Catalog значення має лишатися порожнім, а не «0».
    return f'=IFERROR(IF({found}="","",{found}),"")'


def _header_cells(sheet, names: Sequence[str]) -> list[WriteOnlyCell]:
    font = Font(bold=True)
    cells = []
    for name in names:
        cell = WriteOnlyCell(sheet, value=name)
        cell.font = font
        cells.append(cell)
    return cells


def _new_sheet(
    workbook: Workbook, name: str, columns: Sequence[str], width: int, *, hidden: Sequence[int] = ()
):
    sheet = workbook.create_sheet(title=name[:31])
    for position in hidden:  # службові колонки (ключі для формул) — сховані
        sheet.column_dimensions[get_column_letter(position + 1)].hidden = True
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(max(width, 1))}1"
    sheet.append(_header_cells(sheet, columns))
    return sheet


def _save(workbook: Workbook, path: Path) -> None:
    fd, tmp_name = tempfile.mkstemp(suffix=".xlsx", dir=path.parent)
    os.close(fd)
    try:
        workbook.save(tmp_name)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _clean(value: object) -> object:
    if isinstance(value, str):
        return re.sub(_ILLEGAL_XML_CHARS, "", value)[:_MAX_CELL_CHARS]
    return value


def _sanitize_strings(frame: pl.DataFrame) -> pl.DataFrame:
    text_cols = [c for c, t in frame.schema.items() if t == pl.String]
    if not text_cols:
        return frame
    return frame.with_columns(
        pl.col(c).str.replace_all(_ILLEGAL_XML_CHARS, "").str.slice(0, _MAX_CELL_CHARS) for c in text_cols
    )
