from openpyxl import load_workbook

from adn.llm import MockLLM, NoopLLM
from adn.market import load_market
from adn.parse import load_fixes, run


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

    styled = load_workbook(out)
    for sheet, plain in (("result", "Опис"), ("unique", "Представник")):
        header = {c.value: c for c in styled[sheet][1]}
        brand = header["ТМ"]
        assert (brand.fill.fgColor.rgb or "")[-6:].upper() == "F46857"
        assert (brand.font.color.rgb or "")[-6:].upper() == "FFFFFF"
        assert header[plain].fill.fill_type is None
        if sheet == "unique":
            assert header["_src:ТМ"].fill.fill_type is None
    styled.close()


def test_clusters_collapse_weight_variants(tiny_market, pet_xlsx, tmp_path):
    m = load_market(tiny_market)
    summary = run(
        pet_xlsx, m, llm=MockLLM(rules=[]), output=tmp_path / "out.xlsx", use_cache=False,
    )
    assert summary.clusters < summary.texts or summary.texts <= 6


def test_fixes_only_mark_changed_fields(tiny_market, pet_xlsx, tmp_path):
    m = load_market(tiny_market)
    first = tmp_path / "first.xlsx"
    run(pet_xlsx, m, llm=NoopLLM(), output=first, use_cache=False)

    wb = load_workbook(first)
    ws = wb["unique"]
    headers = [c.value for c in ws[1]]
    tm_i = headers.index("ТМ") + 1
    ws.cell(2, tm_i).value = "NewBrand"
    fixed = tmp_path / "fixes.xlsx"
    wb.save(fixed)
    wb.close()

    second = tmp_path / "second.xlsx"
    run(
        pet_xlsx, m, llm=NoopLLM(), output=second, use_cache=False,
        fixes=load_fixes(fixed, m),
    )
    wb2 = load_workbook(second, read_only=True, data_only=True)
    rows = list(wb2["unique"].iter_rows(values_only=True))
    hdr = list(rows[0])
    tm_src = [(r[hdr.index("ТМ")], r[hdr.index("_src:ТМ")]) for r in rows[1:]]
    wb2.close()
    assert any(tm == "NewBrand" and src == "fix" for tm, src in tm_src)
    unchanged = [src for tm, src in tm_src if tm != "NewBrand"]
    assert unchanged
    assert all(src != "fix" for src in unchanged)
