"""Читання (Polars + calamine) і запис (openpyxl, потоково) xlsx-таблиць."""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

import polars as pl
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from rapidfuzz import fuzz, process

logging.getLogger("fastexcel").setLevel(logging.ERROR)

SUPPORTED_SUFFIXES = {".xlsx", ".xlsm"}
# Керівні символи, які Excel не приймає (див. openpyxl.cell.cell.ILLEGAL_CHARACTERS_RE).
_ILLEGAL_XML_CHARS = r"[\x00-\x08\x0B\x0C\x0E-\x1F]"
_MAX_CELL_CHARS = 32_767


class TableError(ValueError):
    """Проблема з вхідним файлом або колонкою."""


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
    sheet = workbook.create_sheet(title=sheet_name[:31])
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(max(safe.width, 1))}1"

    header_font = Font(bold=True)
    header = []
    for name in safe.columns:
        cell = WriteOnlyCell(sheet, value=name)
        cell.font = header_font
        header.append(cell)
    sheet.append(header)
    for row in safe.iter_rows():
        sheet.append(row)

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


def _sanitize_strings(frame: pl.DataFrame) -> pl.DataFrame:
    text_cols = [c for c, t in frame.schema.items() if t == pl.String]
    if not text_cols:
        return frame
    return frame.with_columns(
        pl.col(c).str.replace_all(_ILLEGAL_XML_CHARS, "").str.slice(0, _MAX_CELL_CHARS) for c in text_cols
    )
