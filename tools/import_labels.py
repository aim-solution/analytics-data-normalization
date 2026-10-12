"""Розмічена labeling_queue.xlsx → taxonomy_manual + aliases_manual.

Аналітик працює лише в xlsx. CSV словника не редагує.
Порожня колонка Alias — беремо чернетку з фрагмента (без ваги/фасування).
"""
import argparse, csv, os, sys
import openpyxl

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from adn.ctx import rel
from normalizer.alias_draft import GENERIC, suggest_alias  # noqa: F401
from normalizer.config import Project
from normalizer.textnorm import fold


def import_labels(project_path, labeled_path, sheet="labeling_queue", dry_run=False):
    p = Project(project_path)
    wb = openpyxl.load_workbook(labeled_path, read_only=True, data_only=True)
    if sheet not in wb.sheetnames:
        raise SystemExit(f"Немає аркуша {sheet!r}. Є: {wb.sheetnames}")
    it = wb[sheet].iter_rows(values_only=True)
    hdr = list(next(it))
    idx = {h: i for i, h in enumerate(hdr) if h}
    if "Subbrand" not in idx:
        raise SystemExit("У файлі немає колонки Subbrand")
    tax_rows, seen_tax = [], set()
    alias_rows, seen_alias = [], set()
    skipped = []
    folded_frags = []
    labeled_frags = []
    rows = list(it)
    for r in rows:
        frag = ""
        for col in ("Фрагмент (представник)", "Фрагмент", "_item_text"):
            if col in idx:
                frag = str(r[idx[col]] or "").strip()
                break
        occ = r[idx["Входжень"]] if "Входжень" in idx and r[idx["Входжень"]] else 1
        try:
            occ = int(occ)
        except (TypeError, ValueError):
            occ = 1
        if frag:
            folded_frags.append((fold(frag), occ))
            sb0 = str(r[idx["Subbrand"]] or "").strip()
            if sb0:
                labeled_frags.append((fold(frag), sb0))
    for r in rows:
        sb = str(r[idx["Subbrand"]] or "").strip()
        if not sb:
            continue
        if sb not in seen_tax and sb not in p.taxonomy:
            seen_tax.add(sb)
            tax_rows.append([
                sb,
                str(r[idx["Type"]] or "").strip() if "Type" in idx else "",
                "",
                "",
                str(r[idx["Brand"]] or "").strip() if "Brand" in idx else "",
                str(r[idx["Form type"]] or "").strip() if "Form type" in idx else "",
                "labeling_queue",
            ])
        frag = ""
        for col in ("Фрагмент (представник)", "Фрагмент", "_item_text"):
            if col in idx:
                frag = str(r[idx[col]] or "").strip()
                break
        alias = str(r[idx["Alias"]] or "").strip() if "Alias" in idx else ""
        if not alias:
            alias = suggest_alias(frag)
        if not alias:
            skipped.append((frag[:60] or "(порожньо)", "немає безпечного префіксу"))
            continue
        key = fold(alias)
        if frag and key not in fold(frag):
            skipped.append((alias, "fold(аліас) не є підрядком fold(фрагмента)"))
            continue
        if len(key) < 3 or key in GENERIC:
            skipped.append((alias, "закороткий або занадто загальний"))
            continue
        if key in seen_alias or key in p.aliases:
            skipped.append((alias, "уже в словнику"))
            continue
        hits = sum(occ for ff, occ in folded_frags if key in ff)
        hit_lines = {sb2 for ff, sb2 in labeled_frags if key in ff}
        if len(hit_lines) > 1:
            skipped.append((alias, "аліас веде до кількох Subbrand у черзі"))
            continue
        seen_alias.add(key)
        alias_rows.append([alias, sb, "labeling_queue", frag[:200], hits])
    wb.close()
    alias_rows.sort(key=lambda x: -x[4])
    print(f"Нових суббрендів: {len(tax_rows)}")
    for r in tax_rows[:15]:
        print(f"  {r[0]:40s}  {r[4]}  {r[1]}")
    print(f"Нових аліасів   : {len(alias_rows)}")
    for r in alias_rows[:8]:
        print(f"  {r[0][:44]:44s} → {r[1]:28s}  ~{r[4]} входжень у черзі")
    if skipped:
        print(f"Пропущено аліасів: {len(skipped)}")
        why = {}
        for _, reason in skipped:
            why[reason] = why.get(reason, 0) + 1
        for reason, n in sorted(why.items(), key=lambda kv: -kv[1])[:6]:
            print(f"  {n:4d}  {reason}")
        print("  приклади:")
        for alias, reason in skipped[:6]:
            print(f"    {reason}: {alias!r}")
    if dry_run:
        print("\n--dry-run: нічого не записано")
        return len(tax_rows)
    d = os.path.join(project_path, "dict")
    os.makedirs(d, exist_ok=True)
    n_tax = _append(os.path.join(d, "taxonomy_manual.csv"),
                    ["subbrand", "type", "holding", "brand_group", "brand",
                     "form_type", "approved_by"], tax_rows)
    n_al = _append(os.path.join(d, "aliases_manual.csv"),
                   ["alias", "subbrand", "approved_by", "note"],
                   [row[:4] for row in alias_rows])
    print(f"Дописано {n_tax} суббрендів і {n_al} аліасів у {rel(d)}")
    print("Далі: adn run — matcher читає aliases_manual одразу, dict build не потрібен.")
    return n_tax


def _append(path, header, rows, key_col=0):
    known = set()
    if os.path.exists(path) and os.path.getsize(path) > 0:
        with open(path, encoding="utf-8") as f:
            known = {r[header[key_col]] for r in csv.DictReader(f) if r.get(header[key_col])}
    new = [r for r in rows if r[key_col] not in known]
    if not new:
        return 0
    exists = os.path.exists(path) and os.path.getsize(path) > 0
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(header)
        w.writerows(new)
    return len(new)


def apply_workbook(project_path, path, *, dry_run=False, author="analyst"):
    """Один вхід: xlsx з labeling_queue і/або review_queue."""
    wb = openpyxl.load_workbook(path, read_only=True)
    sheets = set(wb.sheetnames)
    wb.close()
    ran = []
    if "labeling_queue" in sheets:
        import_labels(project_path, path, dry_run=dry_run)
        ran.append("labeling_queue")
    if "review_queue" in sheets:
        from tools.ingest_review import apply_review
        apply_review(project_path, path, author=author, dry_run=dry_run)
        ran.append("review_queue")
    if not ran:
        raise SystemExit(
            f"Немає аркуша labeling_queue або review_queue. Є: {sorted(sheets)}")
    return ran


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--labeled", required=True)
    ap.add_argument("--sheet", default="labeling_queue")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    import_labels(a.project, a.labeled, a.sheet, a.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
