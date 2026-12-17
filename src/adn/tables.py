"""Читання (Polars + calamine) і запис xlsx-таблиць: openpyxl (потоково) для звичайного результату,
XlsxWriter для книги з Catalog — лише він записує формулу разом із її значенням."""

from __future__ import annotations

import datetime as dt
import logging
import math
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
from openpyxl.styles import Font, PatternFill, Protection
from openpyxl.utils import get_column_letter
from rapidfuzz import fuzz, process
from xlsxwriter import Workbook as XlsxBook
from xlsxwriter.utility import quote_sheetname, xl_col_to_name

logging.getLogger("fastexcel").setLevel(logging.ERROR)

SUPPORTED_SUFFIXES = {".xlsx", ".xlsm"}
# Керівні символи, які Excel не приймає (див. openpyxl.cell.cell.ILLEGAL_CHARACTERS_RE).
_ILLEGAL_XML_CHARS = r"[\x00-\x08\x0B\x0C\x0E-\x1F]"
_MAX_CELL_CHARS = 32_767


class TableError(ValueError):
    """Проблема з вхідним файлом або колонкою."""


# Клітинка даних зі значенням research (його джерело й обґрунтування — в аркуші Catalog).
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
    від випадкових змін). `key` — колонка ключа групи (та сама прихована колонка є в аркуші даних);
    `fields` — характеристика → її колонка. `choices` — колонка → допустимі значення (випадний список)."""

    header: Sequence[str]
    rows: Sequence[Sequence[CatalogCell]]
    key: str
    fields: dict[str, str] = field(default_factory=dict)
    hidden: Sequence[str] = ()
    choices: dict[str, Sequence[str]] = field(default_factory=dict)
    numbers: Sequence[str] = ()  # колонки вимірів: Excel приймає лише число
    widths: dict[str, float] = field(default_factory=dict)


_EDITABLE = {CellState.RESEARCH, CellState.ANALYST, CellState.OPEN}
_LIST_LIMIT = 255  # Excel: формула списку валідації — до 255 символів
_URL_LIMIT = 2079  # Excel: довше посилання не відкривається
_COLORS = {CellState.RESEARCH: "#FFFF00", CellState.ANALYST: "#C6EFCE", CellState.DECIDED: "#F2F2F2"}
# Текст — завжди текст: опис «=SUM(...)», «http://…» чи «00123» не стає формулою, посиланням чи числом.
_BOOK_OPTIONS = {
    "strings_to_formulas": False,
    "strings_to_urls": False,
    "strings_to_numbers": False,
    "remove_timezone": True,
    "constant_memory": True,  # рядок за рядком, як потоковий openpyxl: сотні тисяч рядків без зайвої пам'яті
}


def write_research_workbook(
    data: pl.DataFrame,
    path: Path,
    *,
    catalog: CatalogSheet,
    cells: Sequence[LookupCells],
    hidden_columns: Sequence[str] = (),
    sheet_name: str = "data",
    catalog_sheet: str = "Catalog",
) -> None:
    """Книга: аркуш даних + аркуш Catalog. Клітинка з research — жовта формула, що бере значення групи
    з Catalog, із уже записаним результатом.

    Правка в Catalog одразу видна в аркуші даних у Excel. Програми, що читають книгу без перерахунку
    (pandas, Power Query, сам ADN), бачать записаний результат: той, що дав ADN, або той, що Excel
    порахував і зберіг після правки. Без ключа групи в даних чи колонки характеристики в Catalog
    клітинка лишається звичайним значенням."""
    path.parent.mkdir(parents=True, exist_ok=True)
    safe = _sanitize_strings(data)
    header = list(catalog.header)
    rows = len(catalog.rows)

    def build(target: str) -> None:
        book = XlsxBook(target, _BOOK_OPTIONS)
        styles = _Styles(book)
        sheet = book.add_worksheet(sheet_name[:31])
        # Catalog створюється другим (порядок аркушів), але заповнюється після даних: constant_memory
        # пише кожен аркуш лише рядок за рядком.
        lookup = book.add_worksheet(catalog_sheet[:31])
        formulas = _lookup_formulas(safe, catalog, cells, quote_sheetname(lookup.name), rows)
        _write_data(sheet, safe, hidden_columns, formulas, styles)
        _write_catalog(lookup, catalog, header, styles)
        book.close()

    _save_with(build, path)


class _Styles:
    """Формати клітинок XlsxWriter: створюються один раз на поєднання ознак."""

    def __init__(self, book: XlsxBook) -> None:
        self._book = book
        self._made: dict[tuple, object] = {}

    def get(self, *, fill: str = "", grey: bool = False, link: bool = False, unlocked: bool = False,
            bold: bool = False, number: str = "") -> object | None:
        key = (fill, grey, link, unlocked, bold, number)
        if not any(key):
            return None
        if key not in self._made:
            spec: dict[str, object] = {}
            if fill:
                spec |= {"bg_color": fill, "pattern": 1}
            if grey:
                spec["font_color"] = "#808080"
            if link:
                spec |= {"font_color": "#0563C1", "underline": 1}
            if unlocked:
                spec["locked"] = False
            if bold:
                spec["bold"] = True
            if number:
                spec["num_format"] = number
            self._made[key] = self._book.add_format(spec)
        return self._made[key]


def _lookup_formulas(
    data: pl.DataFrame, catalog: CatalogSheet, cells: Sequence[LookupCells], sheet: str, rows: int
) -> dict[str, tuple[list[bool], str]]:
    """Колонка даних → (маска рядків, шаблон формули з {row} — номером рядка в Excel).

    INDEX/MATCH за ключем групи, а не за позицією: аналітик може сортувати й фільтрувати Catalog.
    Діапазони обмежені рядками Catalog (аркуш захищено — нових рядків там не додати): перерахунок
    у великій книзі швидший, ніж по цілій колонці. Порожня клітинка в Catalog дає порожнечу, а не 0."""
    header = list(catalog.header)
    if not rows or catalog.key not in data.columns or catalog.key not in header:
        return {}
    data_key = xl_col_to_name(data.columns.index(catalog.key))
    group_col = xl_col_to_name(header.index(catalog.key))
    out: dict[str, tuple[list[bool], str]] = {}
    for cell in cells:
        column = catalog.fields.get(cell.field)
        if cell.column not in data.columns or column not in header:
            continue
        value_col = xl_col_to_name(header.index(column))
        found = (
            f"INDEX({sheet}!${value_col}$2:${value_col}${rows + 1},"
            f"MATCH(${data_key}{{row}},{sheet}!${group_col}$2:${group_col}${rows + 1},0))"
        )
        out[cell.column] = (cell.rows.to_list(), f'=IFERROR(IF({found}="","",{found}),"")')
    return out


def _write_data(sheet, data: pl.DataFrame, hidden: Sequence[str], formulas, styles: _Styles) -> None:
    for name in hidden:  # службові колонки (ключі рядка й групи) — сховані
        if name in data.columns:
            position = data.columns.index(name)
            sheet.set_column(position, position, None, None, {"hidden": True})
    sheet.freeze_panes(1, 0)
    sheet.autofilter(0, 0, 0, max(data.width - 1, 0))
    bold = styles.get(bold=True)
    for position, name in enumerate(data.columns):
        sheet.write_string(0, position, name, bold)
    lookups = [formulas.get(name) for name in data.columns]
    for index, row in enumerate(data.iter_rows(), start=1):
        for position, value in enumerate(row):
            lookup = lookups[position]
            if lookup is None or not lookup[0][index - 1]:
                _put(sheet, index, position, value, styles)
                continue
            fill = _COLORS[CellState.RESEARCH]
            formula = lookup[1].format(row=index + 1)
            sheet.write_formula(index, position, formula, styles.get(fill=fill), _cached(value))


def _cached(value: object) -> object:
    """Результат формули, який бачать програми без перерахунку: той самий тип, що й у даних."""
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return ""
    if isinstance(value, bool | int | float | str):
        return value
    return str(value)


def _put(sheet, row: int, col: int, value: object, styles: _Styles, **look: object) -> None:
    """Значення відповідного типу Excel; NaN/нескінченність — порожня клітинка, не помилка Excel."""
    style = styles.get(**look)
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        sheet.write_blank(row, col, None, style)
    elif isinstance(value, bool):
        sheet.write_boolean(row, col, value, style)
    elif isinstance(value, int | float):
        sheet.write_number(row, col, value, style)
    elif isinstance(value, dt.datetime | dt.date | dt.time | dt.timedelta):
        number = "yyyy-mm-dd" if type(value) is dt.date else "yyyy-mm-dd hh:mm:ss"
        if isinstance(value, dt.time | dt.timedelta):
            number = "hh:mm:ss"
        sheet.write_datetime(row, col, value, styles.get(**look, number=number))
    else:
        sheet.write_string(row, col, _clean(value if isinstance(value, str) else str(value)), style)


def _write_catalog(sheet, spec: CatalogSheet, header: list[str], styles: _Styles) -> None:
    for position, name in enumerate(header):
        width = spec.widths.get(name)
        options = {"hidden": True} if name in spec.hidden else None
        if width is not None or options:
            sheet.set_column(position, position, width, None, options)
    sheet.freeze_panes(1, 2)
    sheet.autofilter(0, 0, max(len(spec.rows), 0), max(len(header) - 1, 0))
    # Захищено все, крім клітинок для правок (захист без пароля — від випадкових змін); сортувати,
    # фільтрувати й міняти ширину колонок можна й на захищеному аркуші.
    sheet.protect("", {"autofilter": True, "sort": True, "format_columns": True, "format_rows": True})
    _add_choices(sheet, spec, header)

    bold = styles.get(bold=True)
    for position, name in enumerate(header):
        sheet.write_string(0, position, name, bold)
    for index, line in enumerate(spec.rows, start=1):
        for position, item in enumerate(line):
            look = {
                "fill": _COLORS.get(item.state, ""),
                "unlocked": item.state in _EDITABLE,
                "grey": item.state is CellState.DECIDED,
            }
            if item.link and _link_fits(item.link) and isinstance(item.value, str | int | float):
                text = _clean(str(item.value))
                sheet.write_url(index, position, item.link, styles.get(**look, link=True), text)
            else:
                _put(sheet, index, position, item.value, styles, **look)
            if item.note:
                note = {"author": "ADN", "width": 320, "height": 140}
                sheet.write_comment(index, position, _clean(item.note), note)


def _link_fits(url: str) -> bool:
    """Excel відкриває лише посилання з протоколом і до 2079 символів; інше лишається текстом."""
    return url.startswith(("http://", "https://")) and len(url) <= _URL_LIMIT


def _add_choices(sheet, spec: CatalogSheet, header: list[str]) -> None:
    """Випадний список значень у колонці закритої характеристики."""
    rows = len(spec.rows)
    for column, allowed in spec.choices.items():
        listed = ",".join(allowed or ())
        if column not in header or not rows or not allowed:
            continue
        if any("," in value or '"' in value for value in allowed) or len(listed) > _LIST_LIMIT:
            continue
        position = header.index(column)
        # Попередження, не заборона: аналітик може свідомо вписати кілька значень через «; ».
        sheet.data_validation(
            1, position, rows, position,
            {"validate": "list", "source": list(allowed), "ignore_blank": True, "error_type": "warning"},
        )
    for column in spec.numbers:
        if column not in header or not rows:
            continue
        position = header.index(column)
        # Заборона, не попередження: клітинка одразу йде формулою в дані, а ADN приймає лише одне число
        # в одиниці колонки — «90-100» чи «≈100» інакше потрапили б у дані до наступного запуску.
        sheet.data_validation(
            1, position, rows, position,
            {
                "validate": "decimal",
                "criteria": "between",
                "minimum": -1e15,
                "maximum": 1e15,
                "ignore_blank": True,
                "error_title": "Потрібне число",
                "error_message": f"Одне число в одиниці з назви колонки «{column}», наприклад 95. "
                "Діапазон чи текст ADN не прийме.",
            },
        )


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
    for position in hidden:  # службові колонки (ключі рядка й групи) — сховані
        sheet.column_dimensions[get_column_letter(position + 1)].hidden = True
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(max(width, 1))}1"
    sheet.append(_header_cells(sheet, columns))
    return sheet


def _save(workbook: Workbook, path: Path) -> None:
    _save_with(workbook.save, path)


def _busy(path: Path) -> str:
    return (
        f"Не вдалося записати {path.name}: файл відкрито в іншій програмі (ймовірно, Excel). "
        "Закрийте його й повторіть."
    )


def ensure_writable(path: Path) -> None:
    """Файл можна перезаписати — перевірка до роботи, а не після неї. Windows не дає відкрити на
    запис книгу, відкриту в Excel (відкриття без запису файл не змінює). macOS файл не блокує."""
    if not path.is_file():
        return
    try:
        with open(path, "r+b"):
            pass
    except PermissionError as exc:
        raise TableError(_busy(path)) from exc


def _save_with(write, path: Path) -> None:
    """Запис у тимчасовий файл поруч і заміна: обірваний запис не псує попередній результат."""
    fd, tmp_name = tempfile.mkstemp(suffix=".xlsx", dir=path.parent)
    os.close(fd)
    try:
        write(tmp_name)
        os.replace(tmp_name, path)
    except PermissionError as exc:
        raise TableError(_busy(path)) from exc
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
