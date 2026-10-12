from adn.market import load_market
from adn.scope import drop_reason


def test_hs_prefix_and_keywords(pet_market_path):
    m = load_market(pet_market_path)
    assert drop_reason("AnimAll Snack для собак 500 г", "2309101100", m) is None
    assert drop_reason("Салютіс корм для котів 12 кг", "2309905100", m) is None
    reason = drop_reason("Наповнювач АнімАлл 3,8л", "3307900000", m)
    assert reason and "HS" in reason
    reason = drop_reason("Маркетингові послуги", "2309101100", m)
    assert reason and "негативне" in reason
    reason = drop_reason("щось без тварини", "2309101100", m)
    assert reason and "ключового" in reason


def test_steel_include(steel_market_path):
    m = load_market(steel_market_path)
    assert drop_reason("U-профіль 1,5 мм т(32х200х32 3,000м.)", None, m) is None
    assert drop_reason("Самонаріз для кріплення мет.профілю 5,5х32", None, m)
