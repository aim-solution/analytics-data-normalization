"""Канонічні шаблони входу ПДВ / митниця — не повні ринки."""
from adn.source import CUSTOMS, VAT, detect_source_kind, find_header, resolve_source


def test_find_header_normalizes_quotes():
    headers = ["Кількість (об'єм , обсяг)"]
    assert find_header(headers, VAT.keep[3]) == headers[0]


def test_detect_vat_by_nomenclature():
    headers = [VAT.description, VAT.hs_code, "ТМ", "Номер ПН"]
    assert detect_source_kind(headers) == "vat"
    src = resolve_source(headers)
    assert src.description == VAT.description
    assert src.hs_code == VAT.hs_code
    assert src.split is False
    assert src.keep == []  # канонічний keep у файлі відсутній
    assert VAT.keep[0] in src.missing_keep


def test_detect_customs_prefers_ccd_over_name_prim():
    headers = ["IM_EX", "TNVED", "NAME_PRIM", "CCD_SD_TXT", "USD", "DATA"]
    assert detect_source_kind(headers) == "customs"
    src = resolve_source(headers)
    assert src.description == CUSTOMS.description
    assert src.hs_code == "TNVED"
    assert src.split is True
    assert src.keep == ["DATA", "IM_EX", "USD"]


def test_monitoring_stays_unknown():
    headers = ["KD", "HS Code", "Product name", "Date", "Note"]
    assert detect_source_kind(headers) == "unknown"
    src = resolve_source(headers)
    assert src.description is None
    assert src.keep == []
    assert src.split is False
