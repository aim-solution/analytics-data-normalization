"""Розвідка нового масиву — перший крок при підключенні ринку.

Відповідає на питання «скільки коштуватиме цей ринок»: наскільки описи
повторюються і скільки рішень треба ухвалити, щоб покрити більшість обсягу.

  python3 tools/profile_input.py --input file.xlsx --description-col CCD_SD_TXT \
                                 --hs-col TV --export-clusters data/output/clusters.xlsx

Якщо стиснення патернів високе (унікальних патернів у рази менше, ніж рядків) —
працюють словник і кеш, і холодний старт коштує сотні рішень. Якщо низьке —
опорою стануть ризик-орієнтована черга, вибірковий контроль і детектори аномалій.
"""
import argparse, collections, os, sys
import openpyxl

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from normalizer import ingest, segment
from normalizer.config import Project
from normalizer.prefilter import Prefilter
from normalizer.textnorm import skeleton


def read(path, desc_col, hs_col=None, sheet=0):
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.worksheets[sheet] if isinstance(sheet, int) else wb[sheet]
    it = ws.iter_rows(values_only=True)
    hdr = list(next(it))
    pos = {h: i for i, h in enumerate(hdr) if h is not None}
    if desc_col not in pos:
        raise SystemExit(f"Немає колонки {desc_col!r}. Доступні: {sorted(k for k in pos if k)}")
    out = []
    for n, r in enumerate(it, start=2):
        out.append((n, str(r[pos[desc_col]] or ""), r[pos[hs_col]] if hs_col in pos else None))
    wb.close()
    return out


def coverage_table(counter, marks=(10, 25, 50, 100, 200, 500, 1000)):
    total = sum(counter.values())
    rows = []
    for k in marks:
        if k <= len(counter):
            rows.append((k, sum(v for _, v in counter.most_common(k)) / total))
    return rows


def decisions_for(counter, target):
    total = sum(counter.values())
    run = 0
    for i, (_, v) in enumerate(counter.most_common(), start=1):
        run += v
        if run / total >= target:
            return i
    return len(counter)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--description-col", help="колонка з описом (коли профілю ще немає)")
    ap.add_argument("--project", help="профіль проєкту: тоді спершу застосується префільтр")
    ap.add_argument("--hs-col")
    ap.add_argument("--sheet", default=0)
    ap.add_argument("--export-clusters", help="xlsx з представниками кластерів на розмітку")
    ap.add_argument("--clusters", type=int, default=300)
    a = ap.parse_args(argv)

    if a.project:
        p = Project(a.project)
        segment.configure(p.parse)
        raw = ingest.read_rows(a.input, p.source)
        kept, dropped = Prefilter(p.filters).apply(raw)
        hints = {r["_source_row"]: r for r in kept}
        rows = [(r["_source_row"], str(r.get("description") or ""), r.get("hs_code_n"))
                for r in kept]
        print(f"Рядків у файлі: {len(raw)}")
        print(f"Після префільтра: {len(kept)}  (відсіяно {len(dropped)}, {len(dropped)/max(len(raw),1):.0%})")
        print("Далі всі цифри — по тому, що пройшло префільтр.")
    else:
        if not a.description_col:
            ap.error("вкажіть --project або --description-col")
        try:
            sheet = int(a.sheet)
        except ValueError:
            sheet = a.sheet
        rows = read(a.input, a.description_col, a.hs_col, sheet)
        hints = {}
        print(f"Рядків: {len(rows)}")
        print("Профіль не задано — цифри по всьому файлу, разом з нерелевантними рядками.")
    if not rows:
        print("Нічого не лишилось. Перевірте filters.yaml.")
        return 0

    if a.hs_col or a.project:
        hs = collections.Counter(str(r[2])[:4] for r in rows if r[2] is not None)
        print("\nГрупи кодів (перші 4 цифри):")
        for k, v in hs.most_common(10):
            print(f"  {k}  {v:6d}  {v/len(rows):6.1%}")

    exact = collections.Counter(r[1] for r in rows)
    skel = collections.Counter(skeleton(r[1]) for r in rows)
    print(f"\nОписи:")
    print(f"  унікальних текстів  : {len(exact):6d}  ({len(exact)/len(rows):.1%})")
    print(f"  унікальних патернів : {len(skel):6d}  ({len(skel)/len(rows):.1%})  стиснення {len(rows)/max(len(skel),1):.1f}x")

    items, owner = [], []
    for n, text, _ in rows:
        for fr in segment.parts(text):
            items.append(fr)
            owner.append(n)
    if not items:
        print("\nСегментація не дала жодної позиції — треба налаштувати segment/filters під цей формат.")
        return 0
    isk = collections.Counter(skeleton(f) for f in items)
    print(f"\nТоварні позиції (після сегментації):")
    print(f"  фрагментів          : {len(items):6d}")
    print(f"  унікальних патернів : {len(isk):6d}  ({len(isk)/len(items):.1%})  стиснення {len(items)/max(len(isk),1):.1f}x")
    print("\n  покриття найчастішими патернами:")
    for k, c in coverage_table(isk):
        print(f"    топ {k:5d} патернів -> {c:6.1%} фрагментів")
    print(f"\nОцінка холодного старту:")
    for t in (0.8, 0.9, 0.95):
        print(f"  щоб покрити {t:.0%} обсягу — розмітити приблизно {decisions_for(isk, t)} представників")

    if a.export_clusters:
        rep, seen = [], set()
        for f, n in zip(items, owner):
            s = skeleton(f)
            if s in seen:
                continue
            seen.add(s)
            rep.append((s, f, n, isk[s]))
        rep.sort(key=lambda x: -x[3])
        rep = rep[:a.clusters]
        wb = openpyxl.Workbook(); ws = wb.active; ws.title = "labeling_queue"
        cols = ["#", "Входжень", "Частка обсягу", "Кум. частка", "Рядок-джерело",
                "Фрагмент (представник)", "Subbrand", "Brand", "Type", "Form type",
                "Alias", "Коментар"]
        ws.append(cols)
        total = sum(isk.values()); run = 0
        for i, (s, f, n, c) in enumerate(rep, start=1):
            run += c
            hint = hints.get(n, {}) if a.project else {}
            brand = str(hint.get("_hint_Brand") or "").strip()
            typ = str(hint.get("_hint_Type") or "").strip()
            ws.append([i, c, c / total, run / total, n, f[:400],
                       "", brand, typ, "", "", ""])
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:L{len(rep)+1}"
        for col, w in zip("ABCDEFGHIJKL", (5, 10, 14, 12, 14, 90, 26, 20, 10, 12, 28, 30)):
            ws.column_dimensions[col].width = w
        for r in range(2, len(rep) + 2):
            ws.cell(row=r, column=3).number_format = "0.0%"
            ws.cell(row=r, column=4).number_format = "0.0%"
        os.makedirs(os.path.dirname(a.export_clusters) or ".", exist_ok=True)
        wb.save(a.export_clusters)
        from adn.ctx import rel
        print(f"\nЧергу на розмітку записано: {rel(a.export_clusters)} "
              f"({len(rep)} представників, {run/total:.1%} обсягу)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
