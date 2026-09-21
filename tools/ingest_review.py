"""Зворотний зв'язок: виправлення аналітика -> правила словника.

Аналітик у аркуші review_queue заповнює дві колонки:
  _fix_subbrand — правильний суббренд для цієї позиції (обов'язково)
  _fix_alias    — короткий фрагмент тексту, який ідентифікує товар (за бажанням)

Що з цим робиться:
  є _fix_alias  -> запис у dict/aliases_manual.csv — узагальнює на всі написання
  немає         -> запис у dict/patterns_manual.csv — закриває лише цей патерн

Правило за патерном безпечне, але вузьке; аліас потужніший, але вимагає, щоб
аналітик вказав саме ознаку товару, а не загальне слово. Тому за замовчуванням
пропонується патерн, а аліас — свідомий вибір людини.
"""
import argparse, csv, os, sys
import openpyxl

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from normalizer.config import Project
from normalizer.textnorm import fold, key_exact


def append_rows(path, header, rows, key_col=0):
    known = set()
    if os.path.exists(path):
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--reviewed", required=True, help="xlsx з виправленим аркушем review_queue")
    ap.add_argument("--sheet", default="review_queue")
    ap.add_argument("--author", default=os.environ.get("USER", "analyst"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    p = Project(a.project)
    wb = openpyxl.load_workbook(a.reviewed, read_only=True, data_only=True)
    if a.sheet not in wb.sheetnames:
        raise SystemExit(f"Немає аркуша {a.sheet!r}. Є: {wb.sheetnames}")
    it = wb[a.sheet].iter_rows(values_only=True)
    hdr = list(next(it))
    idx = {h: i for i, h in enumerate(hdr) if h}
    for need in ("_fix_subbrand", "_item_text"):
        if need not in idx:
            raise SystemExit(f"У аркуші немає колонки {need!r} — це файл зі старої версії конвеєра?")

    alias_rows, pattern_rows, confirm_rows, skipped = [], [], [], []
    seen_alias, seen_pattern, seen_confirm = set(), set(), set()
    for r in it:
        fix = str(r[idx["_fix_subbrand"]] or "").strip()
        text = str(r[idx["_item_text"]] or "").strip()
        ok = str(r[idx["_ok"]] or "").strip() if "_ok" in idx else ""
        if ok and not fix:
            # підтвердження: правильним вважається те, що система вже видала
            sb = str(r[idx["Subbrand"]] or "").strip() if "Subbrand" in idx else ""
            pn = str(r[idx["Product name"]] or "").strip() if "Product name" in idx else ""
            if not sb:
                skipped.append((text[:40], "підтверджувати нічого: суббренд порожній — "
                                           "це або нова сутність, або промах префільтра"))
                continue
            sk = key_exact(text)
            if sk in seen_confirm:
                continue
            seen_confirm.add(sk)
            confirm_rows.append([sk, sb, pn, a.author, text[:200]])
            continue
        if not fix or not text:
            continue
        if fix not in p.taxonomy:
            skipped.append((fix, "суббренду немає в таксономії"))
            continue
        alias = str(r[idx["_fix_alias"]] or "").strip() if "_fix_alias" in idx else ""
        if alias:
            if fold(alias) not in fold(text):
                skipped.append((alias, "аліаса немає у тексті позиції"))
                continue
            if len(fold(alias)) < 3:
                skipped.append((alias, "аліас закороткий"))
                continue
            if fold(alias) in p.aliases:
                skipped.append((alias, "аліас уже у словнику"))
                continue
            if fold(alias) not in seen_alias:
                seen_alias.add(fold(alias))
                alias_rows.append([alias, fix, a.author, "з review_queue"])
        else:
            sk = key_exact(text)
            if sk in p.patterns or sk in seen_pattern:
                continue
            seen_pattern.add(sk)
            pattern_rows.append([sk, fix, a.author, text[:200]])
    wb.close()

    print(f"Підтверджено патернів       : {len(confirm_rows)}")
    print(f"Нових аліасів (узагальнюють): {len(alias_rows)}")
    print(f"Нових правил за патерном    : {len(pattern_rows)}")
    if skipped:
        print(f"Пропущено                   : {len(skipped)}")
        for v, why in skipped[:8]:
            print(f"   {why}: {v!r}")
    if a.dry_run:
        print("\n--dry-run: нічого не записано")
        return 0

    d = os.path.join(a.project, "dict")
    n1 = append_rows(os.path.join(d, "aliases_manual.csv"),
                     ["alias", "subbrand", "approved_by", "note"], alias_rows)
    n2 = append_rows(os.path.join(d, "patterns_manual.csv"),
                     ["pattern", "subbrand", "approved_by", "sample"], pattern_rows)
    n3 = append_rows(os.path.join(d, "patterns_confirmed.csv"),
                     ["pattern", "subbrand", "product_name", "confirmed_by", "sample"],
                     confirm_rows)
    print(f"\nДописано: {n3} підтверджень, {n1} аліасів, {n2} правил за патерном.")
    print("Кеш скидати не треба — він прив'язаний до відбитка словника і оновиться сам.")
    if n1:
        print("Після додавання аліасів перезапустіть tools/build_taxonomy.py.")
    return 0


if __name__ == "__main__":
    main()
