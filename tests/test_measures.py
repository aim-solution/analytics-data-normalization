from adn.market import Field
from adn.measures import (
    apply_measures,
    color_ral,
    dimensions,
    pack_count,
    quantity,
    section_fields,
    volume_l,
    weight_kg,
)

DIM_RULES = {
    "thickness_range": [10, 400],
    "width_range": [100, 2000],
    "length_range": [200, 20000],
}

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

SECTION = {
    "type_column": "Type",
    "type_value": "Профіль",
    "shape_column": "Shape",
    "shapes": {
        "Омега": "омега",
        "U": r"(?i)^u[\s-]*проф",
        "Z": r"(?i)^z[\s-]*проф",
        "C": r"(?i)^[cс][\s-]*проф",
    },
    "thickness_column": "Thickness, m",
    "length_column": "Length, m",
    "dims": ["d1, m", "d2, m", "d3, m", "d4, m", "d5, m"],
}


def test_dimension_cases():
    for frag, th, wd, ln in DIM_CASES:
        dims = dimensions(frag, DIM_RULES)
        if th is None:
            assert dims is None, frag
            continue
        assert dims["thickness"] == th, frag
        assert dims["width"] == wd, frag
        assert dims["length"] == ln, frag


def test_comma_space_not_a_triple():
    dims = dimensions("Izovat 30, 1000х600х100 - 8 упаковок", DIM_RULES)
    assert dims["thickness"] == 100


def test_pack_weight_is_the_last_mass_in_kg():
    assert weight_kg("Фарміна дог сух FUN DOG ADULT 20 kg")[0] == 20
    assert weight_kg("AnimAll Snack для собак 500 г")[0] == 0.5
    assert weight_kg("Салютіс корм 20 кг")[0] == 20
    assert weight_kg("TEAM BREEDER DOG BASIC FISH KG.20 20178")[0] == 20
    assert weight_kg("пробник TEAM BREEDER, 80 грамм")[0] == 0.08
    assert weight_kg("Наповнювач АнімАлл древесный 12 кг (2кг в подарок)")[0] == 12


def test_volume_and_pack():
    assert volume_l("Наповнювач АнімАлл 3,8л силікагель") == 3.8
    assert pack_count("Наповнювач АнімАлл 3,8л (8 шт./ящ.)") == 8


def test_quantity_cases():
    assert quantity("плити 1000х600х50мм - 10 шт") == (10.0, "pcs")
    assert quantity("плити 1000х600х100 - 45 упаковок") == (45.0, "pack")
    assert quantity("мати 1000х600х50 - 100 м2") == (100.0, "m2")


def _dims(text):
    row = section_fields(text, SECTION)
    return (
        row["Shape"], row["Length, m"], row["Thickness, m"],
        row["d1, m"], row["d2, m"], row["d3, m"], row["d4, m"], row["d5, m"],
    )


def test_u_channel_web_is_the_middle():
    assert _dims("U-профіль 1,5 мм т(32х200х32 3,000м.)") == (
        "U", 3, 0.0015, 0.2, 0.032, 0.032, 0, 0,
    )


def test_asymmetric_flanges_larger_side_first():
    assert _dims("Z-профіль 2,0 мм т(40х80х50 4,000м.)") == (
        "Z", 4, 0.002, 0.08, 0.05, 0.04, 0, 0,
    )


def test_compact_web_flange_lip():
    assert _dims("С-профіль 2,5 мм т(100х50х14 з отворами 0,590м.)") == (
        "C", 0.59, 0.0025, 0.1, 0.05, 0.05, 0.014, 0.014,
    )


def test_five_sides_sort_pairs():
    assert _dims("Z-профіль 2,0 мм т підсилений(14х50х200х45х14 13,000м.)") == (
        "Z", 13, 0.002, 0.2, 0.05, 0.045, 0.014, 0.014,
    )


def test_omega_and_slash_pair():
    assert _dims("Омега-профіль 1,00 мм т(20х20х60х20х20 4,000м.)")[0] == "Омега"
    assert _dims("Z-профіль 2,0 мм т підсилений(150х48/53х18 11,000м.)") == (
        "Z", 11, 0.002, 0.15, 0.053, 0.048, 0.018, 0.018,
    )


def test_length_written_before_the_chain():
    assert _dims("С-профіль 1,5 мм(1,250м. 400х400х200х350)") == (
        "C", 1.25, 0.0015, 0.4, 0.4, 0.35, 0.2, 0.2,
    )
    assert _dims("С-профіль 1,5 мм(0,150м. 25х102х60)") == (
        "C", 0.15, 0.0015, 0.102, 0.06, 0.06, 0.025, 0.025,
    )


def test_ignores_text_that_is_not_a_section():
    assert section_fields("Самонаріз для кріплення мет.профілю 5,5х32", SECTION) == {}


def test_apply_measures_weight_field():
    f = Field(name="Вага за штуку, кг", kind="weight_kg", per="text")
    values, sources, _ = apply_measures("AnimAll Snack для собак 500 г", [f])
    assert values["Вага за штуку, кг"] == 0.5
    assert sources["Вага за штуку, кг"] == "rule"


def test_color_ral():
    assert color_ral("Профнастил RAL 7024 0.5мм") == "7024"
    assert color_ral("Металочерепиця RAL-9005 матова") == "9005"
    assert color_ral("Лист 8017 коричневий", {"colors": r"коричн|сір"}) == "8017"
    assert color_ral("Артикул 2024 рік випуску", {"colors": r"коричн|сір"}) is None


def test_custom_quantity_units():
    extra = {"units": {"ampoule": r"ампул\w*", "box": r"короб\w*"}}
    assert quantity("Ліки 5 мг - 10 ампул", extra) == (10.0, "ampoule")
    assert quantity("Деталі - 5 коробок", extra) == (5.0, "box")


def test_custom_weight_ignore():
    extra = {"ignore": r"подарун\w*|промо"}
    w, _ = weight_kg("Товар 10 кг (2 кг в подарунок)", extra)
    assert w == 10.0


def test_custom_pack_count():
    assert pack_count("Кава в банках (12 банок/ящик)", {"pattern": r"(\d+)\s*банок/ящик"}) == 12

