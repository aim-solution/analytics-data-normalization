import csv

from normalizer.config import Project
from normalizer.resolve import product_name


def test_taxonomy_manual_overlay(tmp_path):
    src = tmp_path / "proj"
    (src / "dict").mkdir(parents=True)
    for name in ("source.yaml", "filters.yaml", "schema.yaml", "rules.yaml", "validators.yaml"):
        (src / name).write_text("{}\n", encoding="utf-8")
    with open(src / "dict" / "taxonomy.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["subbrand", "type", "holding", "brand_group", "brand", "form_type", "n"])
        w.writerow(["IZOVAT 100", "MW", "H", "BG", "IZOVAT", "slab", 10])
    with open(src / "dict" / "taxonomy_manual.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["subbrand", "type", "holding", "brand_group", "brand", "form_type",
                    "approved_by"])
        w.writerow(["NEW WOOL", "MW", "H", "BG", "NEW", "slab", "analyst"])
    p = Project(str(src))
    assert "IZOVAT 100" in p.taxonomy
    assert "NEW WOOL" in p.taxonomy
    assert p.taxonomy["NEW WOOL"]["brand"] == "NEW"


def test_fingerprint_changes_with_manual(tmp_path):
    src = tmp_path / "proj"
    (src / "dict").mkdir(parents=True)
    for name in ("source.yaml", "filters.yaml", "schema.yaml", "rules.yaml", "validators.yaml"):
        (src / name).write_text("{}\n", encoding="utf-8")
    (src / "dict" / "taxonomy.csv").write_text(
        "subbrand,type,holding,brand_group,brand,form_type,n\nA,MW,H,BG,B,slab,1\n",
        encoding="utf-8")
    p1 = Project(str(src))
    (src / "dict" / "taxonomy_manual.csv").write_text(
        "subbrand,type,holding,brand_group,brand,form_type,approved_by\n"
        "B,MW,H,BG,C,slab,x\n",
        encoding="utf-8")
    p2 = Project(str(src))
    assert p1.fingerprint != p2.fingerprint


def test_aliases_manual_overlay_without_build(tmp_path):
    src = tmp_path / "proj"
    (src / "dict").mkdir(parents=True)
    for name in ("source.yaml", "filters.yaml", "schema.yaml", "rules.yaml", "validators.yaml"):
        (src / name).write_text("{}\n", encoding="utf-8")
    (src / "dict" / "aliases.csv").write_text(
        "alias_folded,subbrand,origin\nIZOVAT100,IZOVAT 100,history\n",
        encoding="utf-8")
    (src / "dict" / "aliases_manual.csv").write_text(
        "alias,subbrand,approved_by,note\nPNP,Penoplex General 150,analyst,\n",
        encoding="utf-8")
    p = Project(str(src))
    from normalizer.textnorm import fold
    assert p.aliases["IZOVAT100"]["subbrand"] == "IZOVAT 100"
    assert p.aliases[fold("PNP")]["subbrand"] == "Penoplex General 150"


def test_thickness_not_snapped_to_catalog():
    class P:
        product_index = {("IZOVAT 100", 100): "IZOVAT 100-100"}
        rules = {"product_name": {"template": "{subbrand} {thickness:03d}"}}

    pn, src = product_name("IZOVAT 100", 106, P())
    assert pn == "IZOVAT 100-106"
    assert src == "learned_format"
