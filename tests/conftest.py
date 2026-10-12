from pathlib import Path

import pytest
from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def root():
    return ROOT


@pytest.fixture
def pet_market_path():
    return ROOT / "markets" / "pet-feed.yaml"


@pytest.fixture
def steel_market_path():
    return ROOT / "markets" / "steel-profile.yaml"


def write_xlsx(path: Path, sheet: str, headers: list, rows: list) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(headers)
    for row in rows:
        ws.append(list(row))
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


@pytest.fixture
def pet_xlsx(tmp_path):
    headers = [
        "Номенклатура товарів/послуг", "Код УКТЗЕД", "Дата виписки",
        "Місяць", "Рік", "Кількість (об’єм , обсяг)",
    ]
    rows = [
        ["AnimAll Snack м'ясо качки для собак 500 г", "2309101100", "2023-01-11", 1, 2023, 10],
        ["Анималл вологий корм для котів Тунець в ніжному желе 85г", "2309101100", "2023-01-11", 1, 2023, 24],
        ["Фарміна дог сух FUN DOG ADULT 20 kg", "2309103100", "2023-01-12", 1, 2023, 3],
        ["Маркетингові послуги", None, "2023-01-18", 1, 2023, 1],
        ["Наповнювач АнімАлл 3,8л", "3307900000", "2023-01-11", 1, 2023, 12],
        ["Салютіс. Повнораціонний корм для дорослих котів з куркою, 12 кг", "2309109000", "2023-02-01", 2, 2023, 5],
        ["AnimAll Snack для собак 500 г", "2309101100", "2023-02-01", 2, 2023, 8],
        ["AnimAll Snack для собак 80 г", "2309101100", "2023-02-01", 2, 2023, 2],
    ]
    return write_xlsx(tmp_path / "in.xlsx", "20244069_ПЗ_1", headers, rows)


@pytest.fixture
def tiny_market(tmp_path, pet_market_path):
    dest = tmp_path / "pet.yaml"
    dest.write_text(pet_market_path.read_text(encoding="utf-8"), encoding="utf-8")
    return dest
