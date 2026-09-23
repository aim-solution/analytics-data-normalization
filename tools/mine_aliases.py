"""Активне навчання: видобуває кандидатів в аліаси з еталонних даних.

Ідея: для декларацій, присутніх і в сирому файлі, і в еталоні, беремо фрагменти,
які не закрив трек А, витягуємо з них товщину і шукаємо в еталоні тієї ж декларації
рядок з такою ж товщиною. Якщо суббренд визначається однозначно — це навчальна пара
«текст -> суббренд», з якої народжується аліас.

Кандидат відкидається, якщо в різних місцях веде до різних суббрендів.

Це і є механізм, який замінює суцільний перегляд масиву на підтвердження N пропозицій.
"""
import argparse, collections, csv, os, re, sys
import openpyxl

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from normalizer import ingest, segment
from normalizer.config import Project
from normalizer.env import load_env, get
from normalizer.extract_rules import SubbrandMatcher, dimensions
from normalizer.prefilter import Prefilter
from normalizer.textnorm import fold

STOP = {fold(w) for w in """плити плита пліти вироби виріб марка марки марок мінеральної мінеральна
мінераловатні базальтової вати вата ват будівельні будівництва теплоізоляційні теплоізоляційна
теплоізоляція звукоізоляція теплозвукоізоляція утеплювач для встановлення будівель кількість
полістірольні спінені екструзійні пластмаси пластмас промислові листах синтетичному звязуючому
зв'язуючому торгівельна торгова країна виробник виробництва штук упаковок пачок пачки рулон
матеріал матеріали основі скловолокна щебінь призначені утеплення форми поверхню кромкою краях
рядові додаткову обробку мають кількості пачці пачок пачки плит шт розміром розм марки
xps eps pir pur mw gw sw roll rolls mps pac pal sandwich типу тип клас класу арт артикул
щільністю густиною товщиною розміри виготовлені призначений будівлях будівель""".split()}

TOKEN = re.compile(r"[A-Za-zА-Яа-яІЇЄҐіїєґ][\w\-]{1,}")
BRANDISH = re.compile(r"([A-Za-z]{3,}|[А-ЯІЇЄҐ]{3,})")


def candidates(fragment, dims, max_n=3):
    body = fragment
    if dims and dims.get("dim_span"):
        a, b = dims["dim_span"]
        body = body[:a] + " " + body[b:]
    body = re.sub(r"\d[\d\s.,]*\s*(м3|м2|м\.?кв|шт|пачок|пачки|упаков\w*|плит)", " ", body, flags=re.I)
    toks = [t for t in TOKEN.findall(body)]
    out = []
    for i in range(len(toks)):
        if fold(toks[i]) in STOP or not BRANDISH.fullmatch(toks[i].replace("-", "")):
            continue
        for j in range(i + 1, min(i + max_n, len(toks)) + 1):
            gram = toks[i:j]
            if any(fold(t) in STOP for t in gram):
                break
            c = " ".join(gram)
            if 3 <= len(fold(c)) <= 40:
                out.append(c)
    return out


def gold_index(path, sheet, month):
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb[sheet]
    it = ws.iter_rows(values_only=True)
    hdr = list(next(it)); gi = {h: i for i, h in enumerate(hdr) if h}
    by_key = collections.defaultdict(list)
    for r in it:
        if not any(v is not None for v in r[:16]) or r[gi["Month"]] not in (month, float(month)):
            continue
        d = r[gi["Date"]]
        try: kd = int(float(r[gi["KD"]]))
        except (TypeError, ValueError): kd = r[gi["KD"]]
        try: hs = str(int(float(r[gi["HS Code"]])))
        except (TypeError, ValueError): hs = str(r[gi["HS Code"]])
        sb = str(r[gi["Subbrand"]] or "").strip()
        pn = str(r[gi["Product name"]] or "").strip()
        m = re.search(r"(\d{2,3})\s*$", pn)
        by_key[(kd, d.date() if hasattr(d, "date") else d, hs)].append(
            (sb, int(m.group(1)) if m else None))
    wb.close()
    return by_key


def main(argv=None):
    ap = argparse.ArgumentParser()
    load_env()
    ap.add_argument("--project", default=get("NORMALIZER_PROJECT") or get("ADN_PROJECT"),
                    required=not (get("NORMALIZER_PROJECT") or get("ADN_PROJECT")))
    ap.add_argument("--input", required=True)
    ap.add_argument("--gold", required=True)
    ap.add_argument("--gold-sheet", required=True)
    ap.add_argument("--month", type=int, required=True)
    ap.add_argument("--min-count", type=int, default=2)
    ap.add_argument("--apply", action="store_true", help="дописати однозначні пропозиції в aliases_manual.csv")
    a = ap.parse_args(argv)

    p = Project(a.project)
    gold = gold_index(a.gold, a.gold_sheet, a.month)
    rows = ingest.read_rows(a.input, p.source)
    kept, _ = Prefilter(p.filters).apply(rows)
    m = SubbrandMatcher(p.aliases)

    votes = collections.defaultdict(collections.Counter)   # folded alias -> Counter(subbrand)
    surface = {}
    for rec in kept:
        d = rec.get("date")
        try: kd = int(float(rec.get("company_code")))
        except (TypeError, ValueError): kd = rec.get("company_code")
        g = gold.get((kd, d.date() if hasattr(d, "date") else d, rec.get("hs_code_n")))
        if not g:
            continue
        text = str(rec.get("description") or "")
        for fr in segment.items(text, is_product=lambda f: bool(m.match(f)[0])):
            if m.match(fr)[0]:
                continue
            dims = dimensions(fr, p.rules)
            th = dims["thickness"] if dims else None
            targets = {sb for sb, gth in g if sb and (th is None or gth == th)}
            if len(targets) != 1:
                continue
            t = next(iter(targets))
            for c in candidates(fr, dims):
                votes[fold(c)][t] += 1
                surface.setdefault(fold(c), c)

    proposals = []
    for f, c in votes.items():
        if f in p.aliases:
            continue
        (sb, n), = c.most_common(1)
        if len(c) > 1 or n < a.min_count:          # суперечливий кандидат — відкидаємо
            continue
        proposals.append((surface[f], sb, n))
    # серед кандидатів з тим самим суббрендом лишаємо мінімальні відмітні форми:
    # довші варіанти ("PNP T-15") нічого не додають, якщо коротший ("PNP") однозначний
    proposals.sort(key=lambda x: (len(fold(x[0])), -x[2]))
    minimal, taken = [], []
    for c, sb, n in proposals:
        f = fold(c)
        if any(t in f for t in taken):
            continue
        taken.append(f)
        minimal.append((c, sb, n))
    proposals = sorted(minimal, key=lambda x: -x[2])

    out = os.path.join(a.project, "dict", "aliases_proposed.csv")
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh); w.writerow(["alias", "subbrand", "n_occurrences"])
        w.writerows(proposals)
    print(f"Пропозицій аліасів: {len(proposals)} -> {out}")
    for c, sb, n in proposals[:15]:
        print(f"  {n:4d}  {c!r:40s} -> {sb}")

    if a.apply:
        mined = os.path.join(a.project, "dict", "aliases_mined.csv")
        with open(mined, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["alias", "subbrand", "approved_by", "note"])
            for c, sb, n in proposals:
                w.writerow([c, sb, "mined", f"n={n}"])
        print(f"Записано в {mined} (перезаписується повністю при кожному запуску)")


if __name__ == "__main__":
    main()
