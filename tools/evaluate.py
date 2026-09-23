"""Порівняння виводу конвеєра з еталоном аналітиків.

Чотири блоки (ТЗ 0.2.0):
  1) декларації (ЄДРПОУ + дата + УКТЗЕД)
  2) позиції: суббренд + товщина всередині спільних декларацій
  3) канонічна назва продукту
  4) інші поля — на збігах суббренд+товщина, не лише назви
"""
import argparse, collections, re, sys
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


def thickness_of(r):
    v = r.get("Thickness, mm")
    if v not in (None, ""):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            pass
    m = re.search(r"(\d{2,3})\s*$", str(r.get("Product name") or ""))
    return int(m.group(1)) if m else None


def item_key(r):
    return (norm_pn(r.get("Subbrand")), thickness_of(r))


def f1(tp, fp, fn):
    prec = tp / max(tp + fp, 1)
    rec = tp / max(tp + fn, 1)
    return prec, rec, 2 * prec * rec / max(prec + rec, 1e-9)


def evaluate(gold_path, gold_sheet, pred_path, month, include_production=False):
    F = ["KD", "Date", "Month", "HS Code", "Type", "Country of Producer/ Destination",
         "Producer holding", "Brand group", "Brand", "Subbrand", "Form type", "Product name",
         "prod(sales)/ imp/exp", "Thickness, mm"]
    gold = load(gold_path, gold_sheet, F, month=month)
    if not include_production:
        gold = [r for r in gold if r.get("prod(sales)/ imp/exp") != "production(sales)"]
    pred = load(pred_path, "normalized", F + ["_confidence"])

    gk = collections.defaultdict(list)
    for r in gold:
        gk[key(r)].append(r)
    pk = collections.defaultdict(list)
    for r in pred:
        pk[key(r)].append(r)

    inter = set(gk) & set(pk)
    report = {
        "gold_rows": len(gold),
        "gold_decls": len(gk),
        "pred_rows": len(pred),
        "pred_decls": len(pk),
        "shared_decls": len(inter),
        "missed_decls": len(set(gk) - set(pk)),
        "extra_decls": len(set(pk) - set(gk)),
        "decl_recall": len(inter) / max(len(gk), 1),
        "decl_precision": len(inter) / max(len(pk), 1),
    }

    itp = ifp = ifn = 0
    ntp = nfp = nfn = 0
    field_hits = collections.Counter()
    field_tot = collections.Counter()
    miss_examples = collections.Counter()
    fields = ["Type", "Country of Producer/ Destination", "Producer holding",
              "Brand group", "Brand", "Form type"]
    for k in inter:
        gi = collections.Counter(item_key(r) for r in gk[k])
        pi = collections.Counter(item_key(r) for r in pk[k])
        itp += sum((gi & pi).values())
        ifp += sum((pi - gi).values())
        ifn += sum((gi - pi).values())

        gn = collections.Counter(norm_pn(r["Product name"]) for r in gk[k])
        pn = collections.Counter(norm_pn(r["Product name"]) for r in pk[k])
        ntp += sum((gn & pn).values())
        nfp += sum((pn - gn).values())
        nfn += sum((gn - pn).values())
        for name in (gn - pn):
            miss_examples[name] += 1

        for ik in (gi & pi):
            gr = next(r for r in gk[k] if item_key(r) == ik)
            pr = next(r for r in pk[k] if item_key(r) == ik)
            for c in fields:
                field_tot[c] += 1
                if str(gr.get(c) or "").strip().upper() == str(pr.get(c) or "").strip().upper():
                    field_hits[c] += 1

    ip, ir, i1 = f1(itp, ifp, ifn)
    np_, nr, n1 = f1(ntp, nfp, nfn)
    report.update({
        "item_precision": ip, "item_recall": ir, "item_f1": i1,
        "name_precision": np_, "name_recall": nr, "name_f1": n1,
        "field_accuracy": {c: field_hits[c] / max(field_tot[c], 1) for c in field_tot},
        "missed_names": miss_examples.most_common(12),
    })
    return report


def print_report(r):
    print(f"еталон: {r['gold_rows']} рядків у {r['gold_decls']} деклараціях")
    print(f"вивід : {r['pred_rows']} рядків у {r['pred_decls']} деклараціях")
    print(f"спільних декларацій: {r['shared_decls']}  "
          f"(пропущено {r['missed_decls']}, зайвих {r['extra_decls']})")
    print(f"\nДекларації:")
    print(f"  recall {r['decl_recall']:.1%}   precision {r['decl_precision']:.1%}")
    print(f"\nПозиції (суббренд + товщина) у спільних деклараціях:")
    print(f"  precision {r['item_precision']:.1%}   recall {r['item_recall']:.1%}   "
          f"F1 {r['item_f1']:.1%}")
    print(f"\nНазви продуктів у спільних деклараціях:")
    print(f"  precision {r['name_precision']:.1%}   recall {r['name_recall']:.1%}   "
          f"F1 {r['name_f1']:.1%}")
    print(f"\nТочність полів (на збігах суббренд + товщина):")
    for c, v in r["field_accuracy"].items():
        print(f"  {c:38s} {v:6.1%}")
    print("\nНайчастіше пропущені назви продуктів:")
    for n, c in r["missed_names"]:
        print(f"  {c:4d}  {n}")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--gold", required=True)
    ap.add_argument("--gold-sheet", required=True)
    ap.add_argument("--pred", required=True)
    ap.add_argument("--month", type=int, required=True)
    ap.add_argument("--include-production", action="store_true")
    a = ap.parse_args(argv)
    print_report(evaluate(a.gold, a.gold_sheet, a.pred, a.month, a.include_production))
    return 0


if __name__ == "__main__":
    sys.exit(main())
