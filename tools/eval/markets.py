"""Ринки для вибіркової звірки: де сирий файл, де еталон, яким ключем вони зіставляються.

Ключ вибірки — одиниця, яка однаково визначена в сирому файлі й в еталоні:
- пластики: митна декларація (DEKL_New_Old ↔ Cargo_declaration_key), рядок сирого файлу = декларація;
- ТІМ: компанія × дата (PR, DATA ↔ KD, Date) — у еталоні немає номера декларації.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import polars as pl

INPUT = Path("data/input")
CONFIGS = INPUT / "configs"


@dataclass(frozen=True)
class Market:
    name: str
    raw: Path
    reference: Path
    config: Path
    # Ключ рядка сирого файлу й еталону (рядок; однакові значення — та сама одиниця вибірки).
    raw_key: Callable[[pl.DataFrame], pl.Series]
    ref_key: Callable[[pl.DataFrame], pl.Series]
    # Страта ключа еталону (тип товару, напрям): вибірка бере з кожної, щоб рідкісні типи не випали.
    ref_stratum: Callable[[pl.DataFrame], pl.Series]
    read_reference: Callable[[Path], pl.DataFrame]
    reference_sheet: str | None = None
    drop_raw: tuple[str, ...] = ()  # колонки сирого файлу, яких adn не має бачити (готова відповідь)
    text_column: str = "CCD_SD_TXT"
    commands: tuple[str, ...] = ("filter", "split", "parse")
    source: str = "customs"
    defaults: dict[str, int] = field(default_factory=dict)  # n / out за замовчуванням
    # Розмітка рядок у рядок із сирим файлом (ПДВ: еталон — колонки того самого реєстру), для recon.
    read_labels: Callable[[], pl.DataFrame] | None = None


# ── Пластики 3920 ────────────────────────────────────────────────────────────

PLASTICS_TYPE = (
    "Тип: 1-Листи акрилу; 2-Листи поліестеру; 3-Листи полістиролу; 4-Листи полікарбонату (монолітного)"
)


def _plastics_reference(path: Path) -> pl.DataFrame:
    return pl.read_excel(path)


PLASTICS = Market(
    name="plastics",
    raw=INPUT / "AIM_Data_3920_2026_07-09_Import_Plastics.xlsx",
    reference=INPUT / "3920_Report.xlsx",
    config=CONFIGS / "plastic-sheets.customs.v4.config.yaml",
    raw_key=lambda f: f["DEKL_New_Old"].cast(pl.String),
    ref_key=lambda r: r["Cargo_declaration_key"].cast(pl.String),
    ref_stratum=lambda r: r["Flow"] + " · " + r[PLASTICS_TYPE].cast(pl.String),
    read_reference=_plastics_reference,
    drop_raw=("Type",),
    defaults={"n": 30, "out": 20},
)


# ── ТІМ (теплоізоляція) ──────────────────────────────────────────────────────

TIM_SHEET = "AIM_market_monitoring_2024"


def _tim_reference(path: Path) -> pl.DataFrame:
    ref = pl.read_excel(path, sheet_name=TIM_SHEET)
    return ref.filter(pl.col("prod(sales)/ imp/exp").is_in(["Import", "Export"]))


def _pair(company: pl.Series, date: pl.Series) -> pl.Series:
    return company.cast(pl.String) + "|" + date.cast(pl.Date).cast(pl.String)


TIM = Market(
    name="tim",
    raw=INPUT / "test_tim_2024-12_raw.xlsx",
    reference=INPUT / "AIM_Data_TIM_2024_01-12.xlsx",
    config=CONFIGS / "thermal-insulation.customs.v7.config.yaml",
    raw_key=lambda f: _pair(f["PR"], f["DATA"]),
    ref_key=lambda r: _pair(r["KD"], r["Date"]),
    ref_stratum=lambda r: r["prod(sales)/ imp/exp"] + " · " + r["Type"].cast(pl.String),
    read_reference=_tim_reference,
    defaults={"n": 20, "out": 40},  # ТІМ: parse — найдовший крок; 20 пар ≈ 3 позиції на страту
)


# ── ПДВ: розмітка рядок у рядок із сирим файлом ──────────────────────────────

CACHE = Path("data/eval/_cache")
PDV_KEY = "Реєстраційний №"


def _cached(name: str, build: Callable[[], pl.DataFrame]) -> pl.DataFrame:
    """Розмітку з великих книг читаємо один раз (сотні тисяч рядків), далі — parquet."""
    path = CACHE / f"{name}.parquet"
    if not path.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        build().write_parquet(path)
    return pl.read_parquet(path)


def _pet_labels() -> pl.DataFrame:
    def build() -> pl.DataFrame:
        lab = pl.read_excel(INPUT / "Триплекс_1.xlsx", sheet_name="20244069_ПЗ_1", infer_schema_length=None)
        return lab.filter(pl.col("Код УКТЗЕД").cast(pl.String).str.starts_with("2309"))

    return _cached("pet_labels", build)


PET = Market(
    name="pet",
    raw=INPUT / "test_petfeed_triplex_raw.xlsx",
    reference=INPUT / "Триплекс_1.xlsx",
    config=Path("examples/pet-feed.config.yaml"),
    raw_key=lambda f: f[PDV_KEY].cast(pl.String),
    ref_key=lambda r: r[PDV_KEY].cast(pl.String),
    ref_stratum=lambda r: r["Type of feed"].cast(pl.String) + " · " + r["Appointment"].cast(pl.String),
    read_reference=lambda _: _pet_labels().filter(pl.col("Type") == "Корм для тварин"),
    text_column="Номенклатура товарів/послуг",
    commands=("filter", "parse"),
    source="pdv",
    defaults={"n": 40, "out": 40},
    read_labels=_pet_labels,
)

BENT_LABELS = (
    "Type", "Size Applicable", "Shape", "Length, m", "d1, m", "d2, m", "d3, m", "d4, m", "d5, m",
    "Thickness, m", "Area, m2", "Weight, kg/m", "Weight, kg", "Length, r.m", "Price, hrn",
    "Вага, кг", "Вага, тон", "Вартість, грн", "Вартість тис. грн.", "Метр погоний", "Тис. м.п.",
)  # fmt: skip


def _bent_labels() -> pl.DataFrame:
    return _cached(
        "bent_labels",
        lambda: pl.read_excel(INPUT / "bent-steel-profile.xlsx", infer_schema_length=None),
    )


BENT = Market(
    name="bent",
    raw=INPUT / "bent-steel-profile.xlsx",
    reference=INPUT / "bent-steel-profile.xlsx",
    config=Path("examples/bent-steel-profile.config.yaml"),
    raw_key=lambda f: f[PDV_KEY].cast(pl.String),
    ref_key=lambda r: r[PDV_KEY].cast(pl.String),
    ref_stratum=lambda r: r["Shape"].cast(pl.String),
    read_reference=lambda _: _bent_labels().filter(pl.col("Type") == "Профіль"),
    drop_raw=BENT_LABELS,
    text_column="Номенклатура товарів/послуг",
    commands=("filter", "parse"),
    source="pdv",
    defaults={"n": 40, "out": 60},
    read_labels=_bent_labels,
)

MARKETS = {market.name: market for market in (PLASTICS, TIM, PET, BENT)}
