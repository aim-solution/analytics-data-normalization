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
import argparse, csv, json, os, sys
from datetime import datetime, timezone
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


def _append_events(project_path, events):
    if not events:
        return
    path = os.path.join(project_path, "var", "review_events.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


def apply_review(project_path, reviewed, sheet="review_queue", author="analyst", dry_run=False):
    p = Project(project_path)
    wb = openpyxl.load_workbook(reviewed, read_only=True, data_only=True)
    if sheet not in wb.sheetnames:
        raise SystemExit(f"Немає аркуша {sheet!r}. Є: {wb.sheetnames}")
    it = wb[sheet].iter_rows(values_only=True)
    hdr = list(next(it))
    idx = {h: i for i, h in enumerate(hdr) if h}
    for need in ("_fix_subbrand", "_item_text"):
        if need not in idx:
            raise SystemExit(f"У аркуші немає колонки {need!r} — це файл зі старої версії конвеєра?")

    alias_rows, pattern_rows, confirm_rows, tax_rows, skipped = [], [], [], [], []
    seen_alias, seen_pattern, seen_confirm, seen_tax = set(), set(), set(), set()
    events = []
    now = datetime.now(timezone.utc).isoformat()

    def ev(action, **extra):
        events.append({"ts": now, "project": p.name, "author": author,
                       "action": action, **extra})

    for r in it:
        fix = str(r[idx["_fix_subbrand"]] or "").strip()
        text = str(r[idx["_item_text"]] or "").strip()
        ok = str(r[idx["_ok"]] or "").strip() if "_ok" in idx else ""
        note = str(r[idx["_note"]] or "").strip() if "_note" in idx else ""
        flags = str(r[idx["_flags"]] or "").strip() if "_flags" in idx else ""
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
            confirm_rows.append([sk, sb, pn, author, text[:200]])
            ev("ok", key_exact=sk, subbrand=sb, flags=flags, note=note)
            continue
        if not fix or not text:
            continue
        if fix not in p.taxonomy and fold(fix) not in {fold(s) for s in p.taxonomy}:
            typ = str(r[idx["Type"]] or "").strip() if "Type" in idx else ""
            brand = str(r[idx["Brand"]] or "").strip() if "Brand" in idx else ""
            if typ and brand and fix not in seen_tax:
                seen_tax.add(fix)
                tax_rows.append([
                    fix, typ,
                    str(r[idx["Producer holding"]] or "").strip() if "Producer holding" in idx else "",
                    str(r[idx["Brand group"]] or "").strip() if "Brand group" in idx else "",
                    brand,
                    str(r[idx["Form type"]] or "").strip() if "Form type" in idx else "",
                    author,
                ])
                ev("new_subbrand", key_exact=key_exact(text), subbrand=fix, note=note)
            elif fix not in seen_tax:
                skipped.append((fix, "суббренду немає в таксономії — заповніть Type і Brand у рядку "
                                      "або додайте taxonomy_manual.csv"))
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
                alias_rows.append([alias, fix, author, "з review_queue"])
                ev("fix_alias", key_exact=key_exact(text), subbrand=fix, alias=alias,
                   flags=flags, note=note)
        else:
            sk = key_exact(text)
            if sk in p.patterns or sk in seen_pattern:
                continue
            seen_pattern.add(sk)
            pattern_rows.append([sk, fix, author, text[:200]])
            ev("fix_pattern", key_exact=sk, subbrand=fix, flags=flags, note=note)
    wb.close()

    stats = {
        "confirmed": len(confirm_rows),
        "aliases": len(alias_rows),
        "patterns": len(pattern_rows),
        "taxonomy_manual": len(tax_rows),
        "skipped": skipped,
    }
    print(f"Підтверджено патернів       : {stats['confirmed']}")
    print(f"Нових аліасів (узагальнюють): {stats['aliases']}")
    print(f"Нових правил за патерном    : {stats['patterns']}")
    print(f"Нових суббрендів (manual)   : {stats['taxonomy_manual']}")
    if skipped:
        print(f"Пропущено                   : {len(skipped)}")
        for v, why in skipped[:8]:
            print(f"   {why}: {v!r}")
    if dry_run:
        print("\n--dry-run: нічого не записано")
        return stats

    d = os.path.join(project_path, "dict")
    n1 = append_rows(os.path.join(d, "aliases_manual.csv"),
                     ["alias", "subbrand", "approved_by", "note"], alias_rows)
    n2 = append_rows(os.path.join(d, "patterns_manual.csv"),
                     ["pattern", "subbrand", "approved_by", "sample"], pattern_rows)
    n3 = append_rows(os.path.join(d, "patterns_confirmed.csv"),
                     ["pattern", "subbrand", "product_name", "confirmed_by", "sample"],
                     confirm_rows)
    n4 = append_rows(os.path.join(d, "taxonomy_manual.csv"),
                     ["subbrand", "type", "holding", "brand_group", "brand", "form_type",
                      "approved_by"], tax_rows)
    _append_events(project_path, events)
    print(f"\nДописано: {n3} підтверджень, {n1} аліасів, {n2} правил за патерном, "
          f"{n4} суббрендів manual.")
    print("Кеш скидати не треба — він прив'язаний до відбитка словника і оновиться сам.")
    if n1:
        print("Аліаси вже в matcher (aliases_manual). dict build не потрібен.")
    return stats


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--reviewed", required=True, help="xlsx з виправленим аркушем review_queue")
    ap.add_argument("--sheet", default="review_queue")
    ap.add_argument("--author", default=os.environ.get("USER", "analyst"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    apply_review(a.project, a.reviewed, a.sheet, a.author, a.dry_run)
    return 0


if __name__ == "__main__":
    main()
