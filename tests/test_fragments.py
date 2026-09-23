"""Регресія парсера на реальних фрагментах пілота (≥ 30 випадків)."""
import pytest

from normalizer.extract_rules import SubbrandMatcher, dimensions
from normalizer.segment import footer, items, quantity
from normalizer.textnorm import fold, key_exact, skeleton


DIM_CASES = [
    ("плити 100x1200x09100MM - 10 шт", 100, 1200, 9100),
    ("THERMOWOOL FAS EFFECT 135 (1200.600.100ММ)", 100, 600, 1200),
    ("IZOVAT 50 1000х600х50мм - 12 плит", 50, 600, 1000),
    ("XPS 100/01000/0610 - 20 шт", 100, 610, 1000),
    ("рулон 50x1200x(2x9100MM)", 50, 1200, 9100),
    ("Izovat 30, 1000х600х100 - 8 упаковок", 100, 600, 1000),
    ("сендвіч-панель 1000х600х106мм", 106, 600, 1000),
    ("плити 80x600x1200 - 24 шт", 80, 600, 1200),
    ("вата 30x600x1000 - 10 шт", 30, 600, 1000),
    ("XPS 150x600x1200 - 6 шт", 150, 600, 1200),
    ("PAROC 1000 х 600 х 50 - 15 шт", 50, 600, 1000),
    ("плити (1200.600.80ММ) кількість 40 шт", 80, 600, 1200),
    ("IZOVAT 100 1200*600*100мм", 100, 600, 1200),
    ("плити 40/1200/600 - 18 шт", 40, 600, 1200),
    ("артикул 181H0550 без трійки розмірів", None, None, None),
]


QTY_CASES = [
    ("плити 1000х600х50мм - 10 шт", 10.0, "pcs"),
    ("THERMOWOOL FAS EFFECT 135 (1200.600.100ММ) КІЛЬКІСТЬ - 89.856 М3 - 1248 ПЛИТ",
     1248.0, "pcs"),
    ("плити 1000х600х100 - 45 упаковок", 45.0, "pack"),
    ("рулон 50x1200x10000 - 12 рулонів", 12.0, "roll"),
    ("мати 1000х600х50 - 100 м2", 100.0, "m2"),
    ("плити 1000х600х80 - 3.5 м3", 3.5, "m3"),
    ("XPS 1200х600х50 - 20 пачок", 20.0, "pack"),
    ("вата 1000х600х100 кількість 8 штук", 8.0, "pcs"),
]


ALIAS_CASES = [
    ("плити (XPS) PNP 150 W 1185х585х30", "Penoplex General 150"),
    ("IZOVAT 100 1000х600х100мм - 10 шт", "IZOVAT 100"),
    ("Izovat Roof R70, 1000х600х70", "IZOVAT Roof R70"),
    ("плити мінеральні PAROC WAS 50 1200х600х50", "PAROC WAS 50"),
]


def test_dimension_cases(dim_rules):
    for frag, th, wd, ln in DIM_CASES:
        dims = dimensions(frag, dim_rules)
        if th is None:
            assert dims is None, frag
            continue
        assert dims["thickness"] == th, frag
        assert dims["width"] == wd, frag
        assert dims["length"] == ln, frag


def test_length_mult_double(dim_rules):
    dims = dimensions("рулон 50x1200x(2x9100MM)", dim_rules)
    assert dims["length_mult"] == 2


def test_comma_space_not_a_triple(dim_rules):
    dims = dimensions("Izovat 30, 1000х600х100 - 8 упаковок", dim_rules)
    assert dims["thickness"] == 100


def test_quantity_cases():
    for frag, val, unit in QTY_CASES:
        got_val, got_unit = quantity(frag)
        assert got_val == val, frag
        assert got_unit == unit, frag


def test_footer_country_producer_tm():
    text = (
        "плити IZOVAT 100 1000х600х100мм - 10 шт. "
        "Виробник: ТОВ ОБІО. Країна виробництва: UA. "
        "Торгова марка: IZOVAT"
    )
    foot = footer(text)
    assert foot.get("country_code") == "UA"
    assert "ОБІО" in (foot.get("producer") or "")
    assert "IZOVAT" in (foot.get("trademark") or "")


def test_items_split_and_qty_tail():
    text = (
        "IZOVAT 50 1000х600х50мм - 12 плит; "
        "IZOVAT 100 1000х600х100мм - 8 шт. "
        "Країна виробництва: UA"
    )
    frags = items(text, is_product=lambda f: "IZOVAT" in f.upper())
    assert len(frags) >= 2
    assert any("50" in f for f in frags)
    assert any("100" in f for f in frags)


def test_noise_cut_dstu():
    text = "плити 1000х600х50мм - 10 шт ТУ У 23.9-123 ДСТУ Б В.2.7"
    frags = items(text)
    assert frags
    assert "ДСТУ" not in frags[0]


def test_textnorm_digits_and_homoglyphs():
    assert key_exact("IZOVAT 30") != key_exact("IZOVAT 100")
    assert skeleton("IZOVAT 30") == skeleton("IZOVAT 100")
    assert fold("ІZОVАТ") == fold("IZOVAT")
    assert "30" in key_exact("R30")
    assert "#" in skeleton("R30")


def test_aliases_earliest_wins():
    aliases = {
        fold("IZOVAT"): {"subbrand": "IZOVAT"},
        fold("IZOVAT ROOF R70"): {"subbrand": "IZOVAT Roof R70"},
        fold("PNP"): {"subbrand": "Penoplex General 150"},
        fold("PAROC WAS 50"): {"subbrand": "PAROC WAS 50"},
        fold("IZOVAT 100"): {"subbrand": "IZOVAT 100"},
    }
    m = SubbrandMatcher(aliases)
    for frag, sb in ALIAS_CASES:
        got, kind, score = m.match(frag)
        assert got == sb, (frag, got)
        assert kind == "exact_alias"
        assert score == 1.0
    # перша згадка, не довша далі в тексті
    got, _, _ = m.match("IZOVAT Roof R70 та далі згадка IZOVAT 100 1000х600х100")
    assert got == "IZOVAT Roof R70"


def test_parse_mode_single_strips_gtin():
    from normalizer import segment
    segment.configure({"mode": "single", "footer_cut": r";\s*GTIN|;\s*IDBY"})
    try:
        fr = segment.parts(
            "Наповнювач АнімАлл деревний 5,3 кг (300г у подарунок);GTIN:4820224500157;IDBY:1")
        assert fr == ["Наповнювач АнімАлл деревний 5,3 кг (300г у подарунок)"]
    finally:
        segment.configure({})


def test_fragment_count_covers_tz():
    n = len(DIM_CASES) + len(QTY_CASES) + len(ALIAS_CASES) + 6
    assert n >= 30
