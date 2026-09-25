from normalizer.prefilter import Prefilter


def test_require_hint_keeps_only_matching_type():
    pf = Prefilter({"require_hint": {"Type": "Корм для тварин"}})
    rows = [
        {"description": "Farmina N&D 2 кг", "_hint_Type": "Корм для тварин", "hs_code": "2309"},
        {"description": "Наповнювач АнімАлл", "_hint_Type": "Others", "hs_code": "2309"},
        {"description": "без типу", "hs_code": "2309"},
    ]
    kept, dropped = pf.apply(rows)
    assert len(kept) == 1
    assert kept[0]["description"].startswith("Farmina")
    assert len(dropped) == 2
    assert all("підказка Type" in d["_drop_reason"] for d in dropped)
