from adn.market import MarketError, load_market


def test_load_pet_feed(pet_market_path):
    m = load_market(pet_market_path)
    assert m.id == "pet-feed"
    assert m.description == "Номенклатура товарів/послуг"
    names = [f.name for f in m.fields]
    assert "Appointment" in names
    assert "ТМ" in names
    assert m.hs_prefixes == ["230910", "2309905100"]
    cols = m.all_output_columns()
    assert "Вага за штуку, кг" in cols
    assert m.schema_hash


def test_load_steel_expands_section(steel_market_path):
    m = load_market(steel_market_path)
    cols = m.all_output_columns()
    assert "Shape" in cols
    assert "d1, m" in cols
    assert "Thickness, m" in cols


def test_bad_kind(tmp_path):
    p = tmp_path / "bad.yaml"
    p.write_text(
        "title: x\ninput:\n  description: A\nfields:\n  Q:\n    kind: nope\n",
        encoding="utf-8",
    )
    try:
        load_market(p)
        assert False, "очікувалась MarketError"
    except MarketError as e:
        assert "kind" in str(e)
