"""Читання (Polars + calamine) і запис (openpyxl, потоково) xlsx-таблиць."""

from __future__ import annotations

import logging
import os
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

import polars as pl
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.comments import Comment
from openpyxl.styles import Font, PatternFill, Protection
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


# Клітинка даних, яку книга тягне формулою з аркуша Catalog (INDEX/MATCH за ключем групи).
HIGHLIGHT = PatternFill(fill_type="solid", start_color="FFFF00", end_color="FFFF00")
UNLOCKED = Protection(locked=False)


@dataclass(frozen=True)
class LookupCells:
    column: str  # колонка даних
    field: str  # характеристика: її колонка в Catalog
    rows: pl.Series  # маска рядків файлу, де клітинка береться з Catalog


def read_table(path: Path, sheet: str | None = None) -> pl.DataFrame:
    if not path.is_file():
        raise TableError(f"Файл не знайдено: {path}")
    if path.suffix.lower() not in SUPPORTED_SUFFIXES:
        raise TableError(f"Підтримується лише xlsx/xlsm, отримано {path.suffix or 'без розширення'}")
    try:
        frame = pl.read_excel(path, sheet_name=sheet) if sheet else pl.read_excel(path, sheet_id=1)
    except Exception as exc:  # fastexcel кидає власні типи помилок
        raise TableError(f"Не вдалося прочитати {path.name}: {_explain_io(exc)}") from exc
    if frame.width == 0:
        raise TableError(f"{path.name}: аркуш порожній")
    return frame


def peek_columns(path: Path) -> list[str]:
    """Назви колонок першого аркуша (читається лише заголовок) — щоб визначити джерело файлу."""
    try:
        return pl.read_excel(path, sheet_id=1, read_options={"n_rows": 1}).columns
    except Exception as exc:  # fastexcel кидає власні типи помилок
        raise TableError(f"Не вдалося прочитати {path.name}: {_explain_io(exc)}") from exc


def _explain_io(exc: Exception) -> str:
    """Файл, відкритий в Excel, блокується (Windows): пояснюємо дію замість системного коду."""
    text = str(exc)
    low = text.lower()
    if any(m in low for m in ("os error 32", "os error 5", "permission denied", "used by another process")):
        return "файл відкрито в іншій програмі (ймовірно, Excel). Закрийте його й повторіть."
    return text


def sheet_names(path: Path) -> list[str]:
    """Аркуші книги (без читання даних). Запис на місці зберігає лише один аркуш."""
    import fastexcel

    try:
        return list(fastexcel.read_excel(path).sheet_names)
    except Exception as exc:  # fastexcel кидає власні типи помилок
        raise TableError(f"Не вдалося прочитати {path.name}: {_explain_io(exc)}") from exc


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


class CellState(StrEnum):
    """Стан клітинки характеристики в Catalog: як вона виглядає і чи її можна правити."""

    RESEARCH = "research"  # значення від Researcher — жовта, редагується
    ANALYST = "analyst"  # правка аналітика — зелена, редагується
    OPEN = "open"  # значення немає — біла, аналітик може вписати
    DECIDED = "decided"  # визначене з тексту рядків — сіра, лише для перегляду
    PLAIN = "plain"  # службова клітинка (товар, кількість, джерело…) — захищена


@dataclass(frozen=True)
class CatalogCell:
    value: object
    state: CellState = CellState.PLAIN
    note: str = ""  # коментар клітинки (обґрунтування, усі джерела)
    link: str = ""  # гіперпосилання


@dataclass(frozen=True)
class CatalogSheet:
    """Аркуш Catalog — довідник: рядок на групу товарів, колонка на характеристику.

    Редагуються лише клітинки станів RESEARCH / ANALYST / OPEN (решта захищена; захист без пароля —
    від випадкових змін). `key` — колонка ключа групи, за нею формула аркуша даних знаходить рядок;
    `fields` — характеристика → її колонка. `choices` — колонка → допустимі значення (випадний список)."""

    header: Sequence[str]
    rows: Sequence[Sequence[CatalogCell]]
    key: str
    fields: dict[str, str] = field(default_factory=dict)
    hidden: Sequence[str] = ()
    choices: dict[str, Sequence[str]] = field(default_factory=dict)
    widths: dict[str, float] = field(default_factory=dict)


_FILLS = {
    CellState.RESEARCH: HIGHLIGHT,
    CellState.ANALYST: PatternFill(fill_type="solid", start_color="C6EFCE", end_color="C6EFCE"),
    CellState.DECIDED: PatternFill(fill_type="solid", start_color="F2F2F2", end_color="F2F2F2"),
}
_EDITABLE = {CellState.RESEARCH, CellState.ANALYST, CellState.OPEN}
_GREY = Font(color="808080")
_LINK = Font(color="0563C1", underline="single")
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

    Формула знаходить рядок групи в Catalog за ключем рядка (колонка `key_column`) і бере клітинку
    з колонки характеристики, тож правка в Catalog одразу видна в робочому аркуші. Значення формул
    не кешуються: книга перераховується під час відкриття (fullCalcOnLoad)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    safe = _sanitize_strings(data)
    workbook = Workbook(write_only=True)
    workbook.calculation = CalcProperties(fullCalcOnLoad=True)
    hidden = [safe.columns.index(name) for name in hidden_columns if name in safe.columns]
    sheet = _new_sheet(workbook, sheet_name, safe.columns, safe.width, hidden=hidden)

    key_letter = get_column_letter(safe.columns.index(key_column) + 1) if key_column in safe.columns else None
    header = list(catalog.header)
    catalog_key = get_column_letter(header.index(catalog.key) + 1)
    lookups = {
        cell.column: (get_column_letter(header.index(catalog.fields[cell.field]) + 1), cell.rows.to_list())
        for cell in cells
        if catalog.fields.get(cell.field) in header
    }
    for position, row in enumerate(safe.iter_rows(), start=2):
        out: list[object] = []
        for name, value in zip(safe.columns, row, strict=True):
            found = lookups.get(name)
            if found is None or key_letter is None or not found[1][position - 2]:
                out.append(value)
                continue
            formula = _lookup_formula(catalog_sheet, catalog_key, found[0], key_letter, position)
            cell = WriteOnlyCell(sheet, value=formula)
            cell.fill = HIGHLIGHT
            out.append(cell)
        sheet.append(out)

    _write_catalog(workbook, catalog_sheet, catalog)
    _save(workbook, path)


def _write_catalog(workbook: Workbook, title: str, spec: CatalogSheet) -> None:
    header = list(spec.header)
    sheet = workbook.create_sheet(title=title)
    # Write-only: розміри колонок, закріплення, фільтр, валідація й захист — до першого рядка.
    for position, name in enumerate(header, start=1):
        dimension = sheet.column_dimensions[get_column_letter(position)]
        if name in spec.widths:
            dimension.width = spec.widths[name]
        if name in spec.hidden:
            dimension.hidden = True
    sheet.freeze_panes = "C2"
    last = get_column_letter(len(header))
    sheet.auto_filter.ref = f"A1:{last}{max(len(spec.rows) + 1, 1)}"
    # Захищено все, крім клітинок для правок; сортувати й фільтрувати можна й на захищеному аркуші.
    sheet.protection = SheetProtection(
        sheet=True, autoFilter=False, sort=False, formatColumns=False, formatRows=False
    )
    _add_choices(sheet, spec, header)

    sheet.append(_header_cells(sheet, header))
    for line in spec.rows:
        out: list[object] = []
        for item in line:
            cell = WriteOnlyCell(sheet, value=_clean(item.value))
            fill = _FILLS.get(item.state)
            if fill is not None:
                cell.fill = fill
            if item.state in _EDITABLE:
                cell.protection = UNLOCKED
            if item.state is CellState.DECIDED:
                cell.font = _GREY
            if item.link:
                cell.hyperlink = item.link
                cell.font = _LINK
            if item.note:
                cell.comment = Comment(_clean(item.note), "ADN", width=320, height=140)
            out.append(cell)
        sheet.append(out)


def _add_choices(sheet, spec: CatalogSheet, header: list[str]) -> None:
    """Випадний список значень у колонці закритої характеристики."""
    rows = len(spec.rows)
    for column, allowed in spec.choices.items():
        listed = ",".join(allowed or ())
        if column not in header or not rows or not allowed:
            continue
        if any("," in value or '"' in value for value in allowed) or len(listed) > _LIST_LIMIT:
            continue
        letter = get_column_letter(header.index(column) + 1)
        # Попередження, не заборона: аналітик може свідомо вписати кілька значень через «; ».
        validation = DataValidation(
            type="list", formula1=f'"{listed}"', allow_blank=True, errorStyle="warning"
        )
        validation.add(f"{letter}2:{letter}{rows + 1}")
        sheet.data_validations.append(validation)  # write-only: без add_data_validation


def _lookup_formula(sheet: str, key_col: str, value_col: str, data_key: str, row: int) -> str:
    found = (
        f"INDEX({sheet}!${value_col}:${value_col},MATCH(${data_key}{row},{sheet}!${key_col}:${key_col},0))"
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
    except PermissionError as exc:
        raise TableError(
            f"Не вдалося записати {path.name}: файл відкрито в іншій програмі (ймовірно, Excel). "
            "Закрийте його й повторіть."
        ) from exc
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
