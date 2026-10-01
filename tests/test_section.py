"""Розміри перерізу з номенклатури. Жовті формули аркуша сюди не входять."""
from normalizer.extract_rules import section_fields

RULES = {
    "section": {
        "type_column": "Type",
        "type_value": "Профіль",
        "shape_column": "Shape",
        "shapes": [
            {"pattern": "омега", "value": "Омега"},
            {"pattern": r"(?i)^u[\s-]*проф", "value": "U"},
            {"pattern": r"(?i)^z[\s-]*проф", "value": "Z"},
            {"pattern": r"(?i)^[cс][\s-]*проф", "value": "C"},
        ],
        "thickness_column": "Thickness, m",
        "length_column": "Length, m",
        "dims": ["d1, m", "d2, m", "d3, m", "d4, m", "d5, m"],
    },
}


def _dims(text):
    row = section_fields(text, RULES)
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
    assert section_fields("Самонаріз для кріплення мет.профілю 5,5х32", RULES) == {}
