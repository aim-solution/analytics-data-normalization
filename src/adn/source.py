"""Два канонічні шаблони сирого входу: ПДВ (ЄРПН) і митниця (імпорт/експорт).

Stakeholder: назви колонок у сирих витягах не змінюються. Це не повні ринки —
лише input.description / hs_code / keep / split. Поля товару й include лишаються
в yaml конкретного ринку.
"""
from __future__ import annotations

from dataclasses import dataclass


def _norm(s: str) -> str:
    return (
        str(s)
        .replace("'", "’")
        .replace("`", "’")
        .replace("\u00a0", " ")
        .strip()
        .casefold()
    )


def find_header(headers: list, *names: str):
    """Повертає фактичну назву колонки з файла, якщо вона збігається з каноном."""
    by_norm = {}
    for h in headers:
        if h is None or str(h).strip() == "":
            continue
        by_norm.setdefault(_norm(str(h)), h)
    for name in names:
        hit = by_norm.get(_norm(name))
        if hit is not None:
            return hit
    return None


@dataclass(frozen=True)
class SourceTemplate:
    kind: str
    label: str
    description: str
    hs_code: str
    hs_aliases: tuple[str, ...]
    keep: tuple[str, ...]
    split: bool


VAT = SourceTemplate(
    kind="vat",
    label="Податкові накладні (ПДВ / ЄРПН)",
    description="Номенклатура товарів/послуг",
    hs_code="Код УКТЗЕД",
    hs_aliases=(),
    keep=(
        "Дата виписки",
        "Місяць",
        "Рік",
        "Кількість (об’єм , обсяг)",
        "Ціна постачання одиниці товару / послуги без урахування податку на додану вартість",
        "Вага, кг",
        "Вартість, грн",
    ),
    split=False,
)

CUSTOMS = SourceTemplate(
    kind="customs",
    label="Митні декларації (Імпорт/Експорт)",
    description="CCD_SD_TXT",
    hs_code="TV",
    hs_aliases=("TNVED",),
    keep=("DATA", "M", "Y", "IM_EX", "KOL1", "USD", "UKR", "PART"),
    split=True,
)

TEMPLATES = (VAT, CUSTOMS)


@dataclass
class ResolvedSource:
    kind: str
    label: str
    description: str | None
    hs_code: str | None
    keep: list[str]
    split: bool
    template: SourceTemplate | None
    missing_required: list[str]
    missing_keep: list[str]


def detect_source_kind(headers: list) -> str:
    """vat | customs | unknown — лише за канонічними назвами колонок."""
    if find_header(headers, VAT.description):
        return "vat"
    if find_header(headers, CUSTOMS.description, "IM_EX", CUSTOMS.hs_code, *CUSTOMS.hs_aliases):
        return "customs"
    return "unknown"


def resolve_source(headers: list) -> ResolvedSource:
    kind = detect_source_kind(headers)
    if kind == "vat":
        tpl = VAT
    elif kind == "customs":
        tpl = CUSTOMS
    else:
        return ResolvedSource(
            kind="unknown",
            label="Невідоме джерело",
            description=None,
            hs_code=None,
            keep=[],
            split=False,
            template=None,
            missing_required=[],
            missing_keep=[],
        )

    description = find_header(headers, tpl.description)
    hs_code = find_header(headers, tpl.hs_code, *tpl.hs_aliases)
    keep = []
    missing_keep = []
    seen: set[str] = set()
    for name in tpl.keep:
        hit = find_header(headers, name)
        if hit is None:
            missing_keep.append(name)
        elif hit not in seen:
            keep.append(hit)
            seen.add(hit)

    missing = []
    if description is None:
        missing.append(tpl.description)
    if hs_code is None:
        missing.append(tpl.hs_code)

    return ResolvedSource(
        kind=tpl.kind,
        label=tpl.label,
        description=description,
        hs_code=hs_code,
        keep=keep,
        split=tpl.split,
        template=tpl,
        missing_required=missing,
        missing_keep=missing_keep,
    )
