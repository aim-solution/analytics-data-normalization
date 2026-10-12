"""Розбір лише за описом. Очікування — колонки аналітика з тих самих рядків."""
from adn.keywords import apply_keywords
from adn.market import load_market
from adn.measures import apply_measures, section_fields, weight_kg

PET = [
    ("AnimAll Snack м'ясо качки на кальцієвій кістці для собак 500 г, 99548",
     {"Appointment": "Собаки", "Type of feed": "Сухий", "ТМ": "AnimAll", "Вага за штуку, кг": 0.5}),
    ("Анималл вологий корм для котів Тунець в ніжному желе 85г",
     {"Appointment": "Коти", "Type of feed": "Вологий", "ТМ": "AnimAll", "Вага за штуку, кг": 0.085}),
    ("Фарміна дог сух FUN DOG ADULT 20 kg",
     {"Appointment": "Собаки", "Type of feed": "Сухий", "ТМ": "Фармина", "Вага за штуку, кг": 20}),
    ("Салютіс. Повнораціонний корм для дорослих котів з куркою, 12 кг",
     {"Appointment": "Коти", "Type of feed": "Сухий", "ТМ": "Салютіс", "Вага за штуку, кг": 12}),
]

STEEL = [
    ("U-профіль 1,5 мм т(32х200х32 3,000м.)",
     {"Shape": "U", "Length, m": 3, "Thickness, m": 0.0015, "d1, m": 0.2, "d2, m": 0.032, "d3, m": 0.032}),
    ("Z-профіль 2,0 мм т(35х76х35 2,000м.)",
     {"Shape": "Z", "Length, m": 2, "Thickness, m": 0.002}),
]


def _parse_text(text, market):
    values, _sources, _checks = apply_measures(text, market.fields)
    kv, _ks, _kc = apply_keywords(text, market.fields)
    values.update({k: v for k, v in kv.items() if k not in values})
    return values


def test_pet_feed_against_analyst_columns(pet_market_path):
    m = load_market(pet_market_path)
    hits = 0
    total = 0
    for text, expect in PET:
        got = _parse_text(text, m)
        for col, want in expect.items():
            total += 1
            if got.get(col) == want:
                hits += 1
            else:
                assert got.get(col) == want, (text, col, got.get(col), want)
    assert hits == total


def test_steel_against_analyst_columns(steel_market_path):
    m = load_market(steel_market_path)
    extra = next(f.extra for f in m.fields if f.kind == "section")
    for text, expect in STEEL:
        got = section_fields(text, extra)
        for col, want in expect.items():
            assert got.get(col) == want, (text, col, got.get(col), want)
        w, _ = weight_kg(text)
        assert w is None
