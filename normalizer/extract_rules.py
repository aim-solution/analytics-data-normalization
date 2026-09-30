"""Крок 3, трек А — словник + регулярні вирази. Детерміновано, безкоштовно."""
import difflib, re
from .textnorm import fold

# Три розміри підряд. Два різні написання, свідомо розділені:
#   A: розділювачі x / х / * / /  — пробіли дозволені     "1000 х 600 х 50", "100/01000/0610"
#   B: розділювачі . або ,        — БЕЗ пробілів          "1200.600.100"
# Кома з пробілом роздільником не вважається: інакше "Izovat 30, 1000х600х100"
# дає хибну трійку (30, 1000, 600).
RE_TRIPLE_X = re.compile(
    r"(?<![\d,.])(\d{2,5})\s*[xх*/]\s*\(?\s*(?:(\d)\s*[xх*]\s*)?(\d{2,5})\s*[xх*/]\s*"
    r"\(?\s*(?:(\d)\s*[xх*]\s*)?(\d{2,5})(?!\d)", re.I)
RE_TRIPLE_DOT = re.compile(r"(?<![\d,.])(\d{2,5})[.,](\d{2,5})[.,](\d{2,5})(?!\d)")

RE_DENSITY = re.compile(r"(?:густина|щільність|плотность|density)\D{0,12}(\d{1,3})(?:[.,]\d+)?\s*(?:кг|kg)?", re.I)
RE_DENSITY2 = re.compile(r"(\d{1,3})\s*(?:кг|kg)\s*/\s*(?:м|m)\s*3", re.I)


def dimensions(fragment, rules):
    """Евристика: з трьох чисел найменше — товщина, найбільше — довжина."""
    cfg = rules.get("dimensions", {})
    tr = cfg.get("thickness_range", [10, 400])
    wr = cfg.get("width_range", [100, 2000])
    lr = cfg.get("length_range", [200, 20000])
    best = None
    found = [(m, (m.group(1), m.group(3), m.group(5)), int(m.group(2) or m.group(4) or 1))
             for m in RE_TRIPLE_X.finditer(fragment)]
    if not found:
        found = [(m, (m.group(1), m.group(2), m.group(3)), 1)
                 for m in RE_TRIPLE_DOT.finditer(fragment)]
    for m, (a, b, c), mult in found:
        nums = sorted(int(x) for x in (a, b, c))
        th, wd, ln = nums[0], nums[1], nums[2]
        if not (tr[0] <= th <= tr[1] and wr[0] <= wd <= wr[1] and lr[0] <= ln <= lr[1]):
            continue
        cand = {"thickness": th, "width": wd, "length": ln, "length_mult": mult,
                "dim_span": m.span()}
        if best is None:
            best = cand
    return best


def density(fragment, whole_text=""):
    for src in (fragment, whole_text):
        m = RE_DENSITY.search(src) or RE_DENSITY2.search(src)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                pass
    return None


RE_GRADE = None      # компілюється з rules.yaml при першому виклику


def brand_of_declaration(record, foot, project):
    """Бренд декларації з ТМ, виробника або самого контрагента."""
    for value in (foot.get("trademark"), foot.get("producer"),
                  record.get("company"), record.get("partner")):
        if not value:
            continue
        f = fold(value)
        if f in project.brand_by_party:
            return project.brand_by_party[f]
        for key, brand in project.brand_by_party.items():   # «ТОВ ОБІО» всередині рядка
            if len(key) >= 5 and key in f:
                return brand
    return None


def contextual_match(fragment, brand, project):
    """«Марка LS» + відомий бренд IZOVAT -> суббренд «IZOVAT LS».

    Українські виробники часто не повторюють бренд у кожній позиції: він названий
    один раз у торговій марці. Без цього контексту «Марка LS» не збігається ні з
    чим, хоча суббренд у словнику є."""
    global RE_GRADE
    if not brand or brand not in project.by_brand:
        return None
    if RE_GRADE is None:
        markers = (project.rules.get("contextual_match") or {}).get(
            "grade_markers", ["марка", "марки", "тип"])
        RE_GRADE = re.compile(r"(?:%s)\s*[:\-]?\s*([A-Za-zА-Яа-яІЇЄіїє0-9][\w.\-]{0,11})"
                              % "|".join(markers), re.I)
    grades = RE_GRADE.findall(fragment)
    if not grades:
        return None
    candidates = {fold(sb): sb for sb in project.by_brand[brand]}
    for g in grades:
        for key in (fold(brand + g), fold(g)):
            if key in candidates:
                return candidates[key]
    return None


class SubbrandMatcher:
    """Зіставлення фрагмента з відомим суббрендом.
    1) точне входження аліасу (найдовший виграє) 2) нечітке зіставлення."""

    MIN_ALIAS_LEN = 3

    def __init__(self, aliases, fuzzy_cutoff=0.86):
        self.exact = {k: v["subbrand"] for k, v in aliases.items()
                      if len(k) >= self.MIN_ALIAS_LEN}
        self.keys = sorted(self.exact, key=len, reverse=True)
        self.cutoff = fuzzy_cutoff

    def add_alias(self, alias, subbrand):
        """Додає правило в живий словник — використовує цикл навчання."""
        k = fold(alias)
        if len(k) < self.MIN_ALIAS_LEN:
            return False
        self.exact[k] = subbrand
        self.keys = sorted(self.exact, key=len, reverse=True)
        return True

    def match(self, fragment):
        """Обирається аліас, що зустрічається НАЙРАНІШЕ у фрагменті, а серед таких —
        найдовший. Позиція важливіша за довжину: у 'Izovat Roof R70, ...' далі в тексті
        може трапитись інша марка, і саме перша згадка називає товар."""
        f = fold(fragment)
        if not f:
            return None, None, 0.0
        best = None
        for k in self.keys:
            if k[0] not in f:
                continue
            i = f.find(k)
            if i < 0:
                continue
            cand = (i, -len(k), k)
            if best is None or cand < best:
                best = cand
        if best:
            return self.exact[best[2]], "exact_alias", 1.0
        # нечітко: беремо буквену «голову» фрагмента (до перших розмірів)
        head = fold(re.split(r"\d{2,}", fragment)[0])
        if len(head) >= 5:
            try:
                from rapidfuzz import fuzz, process
                hit = process.extractOne(head, self.keys, scorer=fuzz.ratio,
                                         score_cutoff=self.cutoff * 100)
                if hit:
                    return self.exact[hit[0]], "fuzzy_alias", hit[1] / 100.0
            except ImportError:
                hit = difflib.get_close_matches(head, self.keys, n=1, cutoff=self.cutoff)
                if hit:
                    return self.exact[hit[0]], "fuzzy_alias", difflib.SequenceMatcher(
                        None, head, hit[0]).ratio()
        return None, None, 0.0


_MASS_AFTER = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(кг|kg|грамм|грам|гр|gr|г|g)\b", re.I)
_MASS_BEFORE = re.compile(r"(?:кг|kg)\s*\.\s*(\d+(?:[.,]\d+)?)", re.I)
_GRAMS = {"г", "g", "гр", "gr", "грам", "грамм"}


def text_fields(fragment, rules):
    """Перше правило, що збіглося. Порядок у yaml — пріоритет."""
    out = {}
    for column, options in (rules.get("from_description") or {}).items():
        for opt in options or []:
            if re.search(opt.get("pattern") or "", fragment or "", re.I):
                out[column] = opt.get("value") or ""
                break
    return out


def pack_weight_kg(fragment, rules):
    """Остання маса в описі. Грами переводяться в кілограми."""
    if "pack_weight" not in rules:
        return None
    text = fragment or ""
    found = []
    for match in _MASS_AFTER.finditer(text):
        found.append((match.start(), match.group(1), match.group(2)))
    for match in _MASS_BEFORE.finditer(text):
        found.append((match.start(), match.group(1), "kg"))
    if not found:
        return None
    _, number, unit = max(found, key=lambda item: item[0])
    value = float(number.replace(",", "."))
    if unit.lower() in _GRAMS:
        value /= 1000
    return round(value, 4)
