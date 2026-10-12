from adn.keywords import BrandMatcher, apply_keywords
from adn.market import Field


def test_cat_wins_when_the_text_says_cats():
    fields = [
        Field(
            name="Appointment",
            kind="values",
            values=["Собаки", "Коти"],
            compiled=[],
        ),
        Field(
            name="Type of feed",
            kind="values",
            values=["Сухий", "Вологий"],
            compiled=[],
        ),
    ]
    import re
    fields[0].compiled = [
        (re.compile(r"кіш|кош|кіт|кот|кет|\bcat\b|kitten", re.I), "Коти"),
        (re.compile(r"собак|дог|\bdog\b|puppy|цуцен", re.I), "Собаки"),
    ]
    fields[1].compiled = [
        (re.compile(r"волог|wet|пауч|желе|підлив", re.I), "Вологий"),
        (re.compile(r"сух|dry|snack|печив|crunch|хруст|повнораціон", re.I), "Сухий"),
    ]
    text = "AnimAll Snack качині слайси у вигляді сердечок для котів 500 г"
    values, sources, _ = apply_keywords(text, fields)
    assert values["Appointment"] == "Коти"
    assert values["Type of feed"] == "Сухий"
    assert sources["Appointment"] == "keyword"


def test_brand_earliest_wins():
    m = BrandMatcher({
        "IZOVAT": ["IZOVAT"],
        "IZOVAT Roof R70": ["IZOVAT Roof R70"],
        "IZOVAT 100": ["IZOVAT 100"],
        "Penoplex General 150": ["PNP"],
        "PAROC WAS 50": ["PAROC WAS 50"],
    })
    got, src = m.match("плити (XPS) PNP 150 W 1185х585х30")
    assert got == "Penoplex General 150"
    got, _ = m.match("IZOVAT Roof R70 та далі згадка IZOVAT 100 1000х600х100")
    assert got == "IZOVAT Roof R70"
    assert src == "keyword"
