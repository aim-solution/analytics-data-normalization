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
_FROM_DESC_CACHE: dict[int, list] = {}


def _compiled_from_description(rules):
    """Як Prefilter: скомпілювати regex один раз; порожні pattern пропускаємо.
    Шукаємо в сирому фрагменті, без fold."""
    cfg = rules.get("from_description") or {}
    key = id(cfg)
    hit = _FROM_DESC_CACHE.get(key)
    if hit is not None:
        return hit
    compiled = []
    for column, options in cfg.items():
        pats = []
        for opt in options or []:
            raw = opt.get("pattern") or ""
            if not raw:
                continue
            pats.append((re.compile(raw, re.I), opt.get("value") or ""))
        if pats:
            compiled.append((column, pats))
    _FROM_DESC_CACHE[key] = compiled
    return compiled


def text_fields(fragment, rules):
    """Перше правило, що збіглося. Порядок у yaml — пріоритет."""
    out = {}
    text = fragment or ""
    for column, pats in _compiled_from_description(rules):
        for rx, value in pats:
            if rx.search(text):
                out[column] = value
                break
    return out


_SECTION_LEN = re.compile(r"(\d+(?:[.,]\d+)?)\s*м(?!м)", re.I)
_SECTION_CHAIN = re.compile(
    r"\d+(?:[.,]\d+)?(?:\s*/\s*\d+(?:[.,]\d+)?)*"
    r"(?:\s*[xх×]\s*\d+(?:[.,]\d+)?(?:\s*/\s*\d+(?:[.,]\d+)?)*)+",
    re.I,
)
_SECTION_MM = re.compile(r"(\d+(?:[.,]\d+)?)\s*мм", re.I)


def _section_num(raw):
    return float(str(raw).replace(",", "."))


def _section_groups(chain):
    groups = []
    for part in re.split(r"\s*[xх×]\s*", chain, flags=re.I):
        nums = [_section_num(x) for x in part.split("/") if x.strip()]
        if nums:
            groups.append(nums)
    return groups


def _section_slots(groups, length_first):
    """Повертає п'ять розмірів у мм: стінка і чотири полиці. Немає полиці — 0."""
    if any(len(g) > 1 for g in groups):
        web = groups[0][0]
        pair = sorted(groups[1], reverse=True)
        lip = groups[-1][0]
        return [web, pair[0], pair[-1], lip, lip]
    nums = [g[0] for g in groups]
    n = len(nums)
    if n == 5:
        inner = sorted((nums[1], nums[3]), reverse=True)
        outer = sorted((nums[0], nums[4]), reverse=True)
        return [nums[2], inner[0], inner[1], outer[0], outer[1]]
    if n == 4 and length_first:
        ordered = sorted(nums, reverse=True)
        ordered.append(ordered[-1])
        return ordered
    if n == 4:
        sides = sorted((nums[1], nums[2]), reverse=True)
        return [nums[0], sides[0], sides[1], nums[3], nums[3]]
    if n == 3 and length_first and nums[0] != nums[2]:
        web = max(nums)
        others = [x for x in nums if x != web]
        if not others:
            others = [web]
        bigger, smaller = max(others), min(others)
        return [web, bigger, bigger, smaller, smaller]
    if n == 3 and (nums[0] == nums[2] or nums[1] == max(nums)):
        sides = sorted((nums[0], nums[2]), reverse=True)
        return [nums[1], sides[0], sides[1], 0, 0]
    if n == 3 and nums[0] == max(nums):
        return [nums[0], nums[1], nums[1], nums[2], nums[2]]
    return None


def section_fields(fragment, rules):
    """Розміри перерізу з дужок номенклатури. Увімкнено блоком rules.section.

    Товщина в мм перед дужками → метри. Ланцюжок aхbхc у дужках — міліметри.
    Довжина — число перед «м» у тих самих дужках. Формули аркуша сюди не входять.
    """
    cfg = rules.get("section") or {}
    if not cfg:
        return {}
    text = fragment or ""
    shape = ""
    for opt in cfg.get("shapes") or []:
        if re.search(opt.get("pattern") or "", text, re.I):
            shape = opt.get("value") or ""
            break
    if not shape:
        return {}
    paren = re.search(r"\(([^)]*)\)", text)
    body = paren.group(1) if paren else ""
    length_m = None
    length_at = None
    len_m = _SECTION_LEN.search(body)
    if len_m:
        length_m = _section_num(len_m.group(1))
        length_at = len_m.start()
    chain_m = _SECTION_CHAIN.search(body)
    length_first = (
        length_at is not None and chain_m is not None and length_at < chain_m.start()
    )
    slots = _section_slots(_section_groups(chain_m.group(0)), length_first) if chain_m else None
    thick_m = None
    head = text[: paren.start()] if paren else text
    mm = _SECTION_MM.search(head)
    if mm:
        thick_m = round(_section_num(mm.group(1)) / 1000, 6)
    out = {}
    type_col = cfg.get("type_column")
    if type_col:
        out[type_col] = cfg.get("type_value") or ""
    shape_col = cfg.get("shape_column")
    if shape_col:
        out[shape_col] = shape
    if length_m is not None and cfg.get("length_column"):
        out[cfg["length_column"]] = round(length_m, 4)
    if thick_m is not None and cfg.get("thickness_column"):
        out[cfg["thickness_column"]] = thick_m
    dim_cols = cfg.get("dims") or []
    if slots:
        for col, mm_val in zip(dim_cols, slots):
            out[col] = round(mm_val / 1000, 6)
    return out


def pack_weight_kg(fragment, rules):
    """Остання маса в описі. Грами → кг. Увімкнено, коли delivery.pack_weight заданий."""
    weight_cfg = ((rules.get("delivery") or {}).get("pack_weight") or {})
    if not weight_cfg:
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
