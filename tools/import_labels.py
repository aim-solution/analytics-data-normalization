"""Розмічена labeling_queue.xlsx → dict/taxonomy_manual.csv."""
import argparse, csv, os, sys
import openpyxl

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from normalizer.config import Project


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
    rows, seen = [], set()
    for r in it:
        sb = str(r[idx["Subbrand"]] or "").strip()
        if not sb or sb in seen or sb in p.taxonomy:
            continue
        seen.add(sb)
        rows.append([
            sb,
            str(r[idx["Type"]] or "").strip() if "Type" in idx else "",
            "",
            "",
            str(r[idx["Brand"]] or "").strip() if "Brand" in idx else "",
            str(r[idx["Form type"]] or "").strip() if "Form type" in idx else "",
            "labeling_queue",
        ])
    wb.close()
    print(f"Нових суббрендів: {len(rows)}")
    for r in rows[:15]:
        print(f"  {r[0]:40s}  {r[4]}  {r[1]}")
    if dry_run or not rows:
        return len(rows)
    path = os.path.join(project_path, "dict", "taxonomy_manual.csv")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    exists = os.path.exists(path) and os.path.getsize(path) > 0
    known = set()
    if exists:
        with open(path, encoding="utf-8") as f:
            known = {row["subbrand"] for row in csv.DictReader(f) if row.get("subbrand")}
    new = [r for r in rows if r[0] not in known]
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(["subbrand", "type", "holding", "brand_group", "brand",
                        "form_type", "approved_by"])
        w.writerows(new)
    print(f"Дописано {len(new)} у {path}")
    return len(new)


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
