"""Порівняння виводу конвеєра з еталоном аналітиків.

Зіставлення на рівні декларації (ЄДРПОУ + дата + код УКТЗЕД), бо саме цей ключ
є в обох таблицях. Далі порівнюються множини назв продуктів і значення полів.
"""
import argparse, collections, sys
import openpyxl


def load(path, sheet, cols, month=None):
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb[sheet]
    it = ws.iter_rows(values_only=True)
    hdr = list(next(it))
    idx = {h: i for i, h in enumerate(hdr) if h}
    out = []
    for r in it:
        if not any(v is not None for v in r[:16]):
            continue
        rec = {c: r[idx[c]] for c in cols if c in idx}
        if month and rec.get("Month") not in (month, float(month)):
            continue
        out.append(rec)
    wb.close()
    return out


def key(r):
    d = r.get("Date")
    try:
        kd = int(float(r.get("KD")))
    except (TypeError, ValueError):
        kd = r.get("KD")
    try:
        hs = str(int(float(r.get("HS Code"))))
    except (TypeError, ValueError):
        hs = str(r.get("HS Code"))
    return (kd, d.date() if hasattr(d, "date") else d, hs)


def norm_pn(s):
    return " ".join(str(s or "").upper().split())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gold", required=True)
    ap.add_argument("--gold-sheet", required=True)
    ap.add_argument("--pred", required=True)
    ap.add_argument("--month", type=int, required=True)
    a = ap.parse_args()

    F = ["KD", "Date", "Month", "HS Code", "Type", "Country of Producer/ Destination",
         "Producer holding", "Brand group", "Brand", "Subbrand", "Form type", "Product name",
         "prod(sales)/ imp/exp"]
    gold = [r for r in load(a.gold, a.gold_sheet, F, month=a.month)
            if r.get("prod(sales)/ imp/exp") != "production(sales)"]
    pred = load(a.pred, "normalized", F + ["_confidence"])

    gk = collections.defaultdict(list)
    for r in gold:
        gk[key(r)].append(r)
    pk = collections.defaultdict(list)
    for r in pred:
        pk[key(r)].append(r)

    print(f"еталон: {len(gold)} рядків у {len(gk)} деклараціях")
    print(f"вивід : {len(pred)} рядків у {len(pk)} деклараціях")
    inter = set(gk) & set(pk)
    print(f"спільних декларацій: {len(inter)}  "
          f"(пропущено {len(set(gk)-set(pk))}, зайвих {len(set(pk)-set(gk))})")

    # покриття декларацій
    print(f"\nRecall по деклараціях : {len(inter)/max(len(gk),1):.1%}")
    print(f"Precision по деклараціях: {len(inter)/max(len(pk),1):.1%}")

    # назви продуктів усередині спільних декларацій
    tp = fp = fn = 0
    field_hits = collections.Counter(); field_tot = collections.Counter()
    miss_examples = collections.Counter()
    for k in inter:
        g = collections.Counter(norm_pn(r["Product name"]) for r in gk[k])
        p = collections.Counter(norm_pn(r["Product name"]) for r in pk[k])
        tp += sum((g & p).values()); fp += sum((p - g).values()); fn += sum((g - p).values())
        for name in (g & p):
            gr = next(r for r in gk[k] if norm_pn(r["Product name"]) == name)
            pr = next(r for r in pk[k] if norm_pn(r["Product name"]) == name)
            for c in ["Type", "Country of Producer/ Destination", "Producer holding",
                      "Brand group", "Brand", "Subbrand", "Form type"]:
                field_tot[c] += 1
                if str(gr.get(c) or "").strip().upper() == str(pr.get(c) or "").strip().upper():
                    field_hits[c] += 1
        for name in (g - p):
            miss_examples[name] += 1
    prec = tp / max(tp + fp, 1); rec = tp / max(tp + fn, 1)
    print(f"\nНазви продуктів усередині спільних декларацій:")
    print(f"  precision {prec:.1%}   recall {rec:.1%}   F1 {2*prec*rec/max(prec+rec,1e-9):.1%}")
    print(f"\nТочність полів (на збігах назви продукту):")
    for c, n in field_tot.most_common():
        print(f"  {c:38s} {field_hits[c]/max(n,1):6.1%}")
    print("\nНайчастіше пропущені назви продуктів:")
    for n, c in miss_examples.most_common(12):
        print(f"  {c:4d}  {n}")


if __name__ == "__main__":
    sys.exit(main())
