from adn.split import Splitter


def test_parse_mode_single_strips_gtin():
    sp = Splitter({"mode": "single", "footer_cut": r";\s*GTIN|;\s*IDBY"})
    fr = sp.fragments(
        "Наповнювач АнімАлл деревний 5,3 кг (300г у подарунок);GTIN:4820224500157;IDBY:1")
    assert fr == ["Наповнювач АнімАлл деревний 5,3 кг (300г у подарунок)"]


def test_items_split_and_qty_tail():
    sp = Splitter(True)
    text = (
        "IZOVAT 50 1000х600х50мм - 12 плит; "
        "IZOVAT 100 1000х600х100мм - 8 шт. "
        "Країна виробництва: UA"
    )
    frags = sp.fragments(text)
    assert len(frags) >= 2
    assert any("50" in f for f in frags)
    assert any("100" in f for f in frags)


def test_noise_cut_dstu():
    sp = Splitter(True)
    frags = sp.fragments("плити 1000х600х50мм - 10 шт ТУ У 23.9-123 ДСТУ Б В.2.7")
    assert frags
    assert "ДСТУ" not in frags[0]
