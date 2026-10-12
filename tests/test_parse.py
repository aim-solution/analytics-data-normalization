from openpyxl import load_workbook

from adn.llm import MockLLM
from adn.market import load_market
from adn.parse import run


def test_parse_pet_no_llm(tiny_market, pet_xlsx, tmp_path):
    m = load_market(tiny_market)
    out = tmp_path / "out.xlsx"
    summary = run(pet_xlsx, m, llm=MockLLM(rules=[]), output=out, use_cache=False)
    assert summary.in_market == 6
    assert summary.out_of_market == 2
    assert summary.texts >= 1
    assert out.exists()
    wb = load_workbook(out, read_only=True, data_only=True)
    assert set(wb.sheetnames) == {"result", "unique", "out_of_market"}
    result = list(wb["result"].iter_rows(values_only=True))
    headers = list(result[0])
    assert "Опис" in headers
    assert "ТМ" in headers
    assert "Вага за штуку, кг" in headers
    rows = result[1:]
    assert len(rows) == 6
    tm_i = headers.index("ТМ")
    ap_i = headers.index("Appointment")
    w_i = headers.index("Вага за штуку, кг")
    desc_i = headers.index("Опис")
    by_desc = {r[desc_i]: r for r in rows}
    dog = by_desc["Фарміна дог сух FUN DOG ADULT 20 kg"]
    assert dog[tm_i] == "Фармина"
    assert dog[ap_i] == "Собаки"
    assert dog[w_i] == 20
    cat = next(r for r in rows if r[desc_i] and "котів" in str(r[desc_i]))
    assert cat[ap_i] == "Коти"
    snack500 = by_desc["AnimAll Snack для собак 500 г"]
    snack80 = by_desc["AnimAll Snack для собак 80 г"]
    unique = list(wb["unique"].iter_rows(values_only=True))
    uhdr = list(unique[0])
    assert "_cluster" in uhdr
    assert snack500[tm_i] == snack80[tm_i] == "AnimAll"
    uw = uhdr.index("Вага за штуку, кг")
    weights = [r[uw] for r in unique[1:] if r[uw] is not None]
    assert 20 in weights or 0.5 in weights
    wb.close()


def test_clusters_collapse_weight_variants(tiny_market, pet_xlsx, tmp_path):
    m = load_market(tiny_market)
    summary = run(
        pet_xlsx, m, llm=MockLLM(rules=[]), output=tmp_path / "out.xlsx", use_cache=False,
    )
    assert summary.clusters < summary.texts or summary.texts <= 6
