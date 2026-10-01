from normalizer.extract_rules import pack_weight_kg, text_fields
from normalizer.pipeline import _apply_delivery

RULES = {
    "from_description": {
        "Appointment": [
            {"value": "Коти", "pattern": r"кіш|кош|кіт|кот|кет|\bcat\b|kitten"},
            {"value": "Собаки", "pattern": r"собак|дог|\bdog\b|puppy|цуцен"},
        ],
        "Type of feed": [
            {"value": "Вологий", "pattern": r"волог|wet|пауч|желе|підлив"},
            {"value": "Сухий", "pattern": r"сух|dry|snack|печив|crunch|хруст|повнораціон"},
        ],
    },
    "delivery": {
        "copy": {
            "ТМ": "Subbrand",
            "Номенклатура": "description",
            "Рядок": "_source_row",
            "Form type": "Type of feed",
        },
        "pack_weight": {
            "column": "Вага за штуку, кг",
            "quantity_field": "qty1",
            "quantity_column": "Кількість",
            "total_kg": "Вага, кг",
            "total_t": "Вага, тонн",
        },
    },
}


def test_cat_wins_when_the_text_says_cats():
    text = "AnimAll Snack качині слайси у вигляді сердечок для котів 500 г"
    assert text_fields(text, RULES)["Appointment"] == "Коти"
    assert text_fields(text, RULES)["Type of feed"] == "Сухий"


def test_pack_weight_is_the_last_mass_in_kg():
    assert pack_weight_kg("Фарміна дог сух FUN DOG ADULT 20 kg", RULES) == 20
    assert pack_weight_kg("AnimAll Snack для собак 500 г", RULES) == 0.5
    assert pack_weight_kg("Салютіс корм 20 кг", RULES) == 20
    assert pack_weight_kg("TEAM BREEDER DOG BASIC FISH KG.20 20178", RULES) == 20
    assert pack_weight_kg("пробник TEAM BREEDER, 80 грамм", RULES) == 0.08
    salutis = "Салютіс. Повнораціонний корм для дорослих котів з куркою, 12 кг"
    assert text_fields(salutis, RULES)["Type of feed"] == "Сухий"
    assert text_fields(salutis, RULES)["Appointment"] == "Коти"


def test_pack_weight_off_without_delivery_config():
    assert pack_weight_kg("корм 20 кг", {"from_description": {}}) is None


def test_empty_from_description_pattern_is_skipped():
    rules = {
        "from_description": {
            "Appointment": [
                {"value": "skip", "pattern": ""},
                {"value": "Коти", "pattern": r"кіт"},
            ],
        },
    }
    assert text_fields("корм для кіт", rules)["Appointment"] == "Коти"


def test_delivery_multiplies_pack_by_invoice_quantity():
    row = {"Subbrand": "Фармина", "Type": "Корм для тварин"}
    rec = {
        "description": "Фарміна дог сух FUN DOG ADULT 20 kg",
        "qty1": 3,
        "_source_row": 10,
    }
    _apply_delivery(row, rec, rec["description"], RULES)
    assert row["ТМ"] == "Фармина"
    assert row["Appointment"] == "Собаки"
    assert row["Type of feed"] == "Сухий"
    assert row["Form type"] == "Сухий"
    assert row["Вага за штуку, кг"] == 20
    assert row["Кількість"] == 3
    assert row["Вага, кг"] == 60
    assert row["Вага, тонн"] == 0.06
    assert row["Рядок"] == 10


def test_delivery_copy_does_not_overwrite_form_type():
    row = {"Subbrand": "X", "Form type": "Already", "Type": "Корм"}
    rec = {"description": "сух корм для собак 5 kg", "qty1": 1, "_source_row": 1}
    _apply_delivery(row, rec, rec["description"], RULES)
    assert row["Form type"] == "Already"
    assert row["Type of feed"] == "Сухий"
