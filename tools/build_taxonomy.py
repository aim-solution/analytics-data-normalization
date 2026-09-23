"""Будує словники проєкту з історичних нормалізованих даних.

Вхід : xlsx з уже нормалізованими рядками (еталон аналітиків)
Вихід: dict/taxonomy.csv, dict/aliases.csv, dict/product_index.csv

Це те, що в пропозиції названо «у вас уже є готовий словник» — він не пишеться
руками, а витягується з роботи, яку аналітики вже зробили.
"""
import argparse, collections, csv, os, re, sys
import openpyxl

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from normalizer.textnorm import fold

COLS = ["Type", "Producer holding", "Brand group", "Brand", "Subbrand", "Form type", "Product name"]


def most_common(counter):
    return counter.most_common(1)[0][0] if counter else ""


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True)
    ap.add_argument("--sheet", required=True)
    ap.add_argument("--out", required=True, help="каталог dict/ проєкту")
    a = ap.parse_args(argv)

    wb = openpyxl.load_workbook(a.source, read_only=True)
    ws = wb[a.sheet]
    rows = ws.iter_rows(values_only=True)
    hdr = list(next(rows))
    idx = {h: i for i, h in enumerate(hdr) if h}
    data = [r for r in rows if any(v is not None for v in r[:16])]
    wb.close()

    tax = collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
    pn_map = collections.defaultdict(collections.Counter)      # (subbrand, thickness) -> product name
    pn_seen = collections.Counter()                            # product name -> n
    for r in data:
        sb = str(r[idx["Subbrand"]] or "").strip()
        if not sb:
            continue
        for c in ["Type", "Producer holding", "Brand group", "Brand", "Form type"]:
            v = r[idx[c]]
            if v:
                tax[sb][c][str(v).strip()] += 1
        pn = str(r[idx["Product name"]] or "").strip()
        if pn:
            pn_seen[(sb, pn)] += 1
            m = re.search(r"(\d{2,3})\s*$", pn)      # хвостове число = товщина
            if m:
                pn_map[(sb, int(m.group(1)))][pn] += 1

    os.makedirs(a.out, exist_ok=True)

    with open(os.path.join(a.out, "taxonomy.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["subbrand", "type", "holding", "brand_group", "brand", "form_type", "n"])
        for sb in sorted(tax):
            t = tax[sb]
            w.writerow([sb, most_common(t["Type"]), most_common(t["Producer holding"]),
                        most_common(t["Brand group"]), most_common(t["Brand"]),
                        most_common(t["Form type"]), sum(t["Type"].values())])
    # Ручні суббренди перекривають згенеровані (і додають нові).
    man_path = os.path.join(a.out, "taxonomy_manual.csv")
    if os.path.exists(man_path):
        with open(man_path, encoding="utf-8") as mf:
            manual = {r["subbrand"]: r for r in csv.DictReader(mf) if r.get("subbrand")}
        if manual:
            with open(os.path.join(a.out, "taxonomy.csv"), encoding="utf-8") as tf:
                existing = list(csv.DictReader(tf))
            by = {r["subbrand"]: r for r in existing}
            by.update({sb: {"subbrand": sb, "type": r.get("type", ""),
                             "holding": r.get("holding", ""),
                             "brand_group": r.get("brand_group", ""),
                             "brand": r.get("brand", ""),
                             "form_type": r.get("form_type", ""),
                             "n": r.get("n", "")} for sb, r in manual.items()})
            with open(os.path.join(a.out, "taxonomy.csv"), "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, ["subbrand", "type", "holding", "brand_group",
                                       "brand", "form_type", "n"])
                w.writeheader()
                for sb in sorted(by):
                    w.writerow(by[sb])
            for sb in manual:
                tax.setdefault(sb, {})

    # аліаси: сам суббренд + усі назви продуктів без хвостової товщини
    aliases = {}
    for sb in tax:
        aliases.setdefault(fold(sb), (sb, "subbrand"))
    for (sb, pn), n in pn_seen.items():
        base = re.sub(r"\s*\d{2,3}\s*$", "", pn).strip()
        if len(fold(base)) >= 4:
            aliases.setdefault(fold(base), (sb, "product_name"))
    # Спочатку намайнені автоматично, потім підтверджені людиною — людина перекриває машину.
    n_manual = 0
    for fname, origin in (("aliases_llm.csv", "llm"), ("aliases_mined.csv", "mined"),
                          ("aliases_manual.csv", "manual")):
        path = os.path.join(a.out, fname)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if row.get("alias") and row.get("subbrand"):
                    aliases[fold(row["alias"])] = (row["subbrand"].strip(), origin)
                    n_manual += 1
    with open(os.path.join(a.out, "aliases.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["alias_folded", "subbrand", "origin"])
        for k in sorted(aliases, key=len, reverse=True):
            w.writerow([k, aliases[k][0], aliases[k][1]])

    # Контрагент -> бренд. Українські виробники часто пишуть у позиції лише марку
    # («Марка LS»), а бренд називають один раз у ТМ/виробнику. Цей словник дозволяє
    # зібрати їх докупи.
    party = collections.defaultdict(collections.Counter)
    for r in data:
        brand = str(r[idx["Brand"]] or "").strip()
        if not brand:
            continue
        for col in ("UA Company", "Foreign partner"):
            v = r[idx[col]] if col in idx else None
            if v:
                party[str(v).strip()][brand] += 1
    with open(os.path.join(a.out, "brand_by_party.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["party_folded", "party", "brand", "n", "share"])
        n_party = 0
        for name, c in sorted(party.items()):
            brand, n = c.most_common(1)[0]
            share = n / sum(c.values())
            if share < 0.9 or len(fold(name)) < 4:
                continue                      # неоднозначний контрагент — пропускаємо
            w.writerow([fold(name), name, brand, n, round(share, 3)])
            n_party += 1

    with open(os.path.join(a.out, "product_index.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["subbrand", "thickness", "product_name", "n"])
        for (sb, th), c in sorted(pn_map.items()):
            pn, n = c.most_common(1)[0]
            w.writerow([sb, th, pn, n])

    print(f"taxonomy: {len(tax)} суббрендів | aliases: {len(aliases)} (з них ручних {n_manual}) "
          f"| product_index: {len(pn_map)} пар (суббренд, товщина) "
          f"| brand_by_party: {n_party} контрагентів")


if __name__ == "__main__":
    main()
