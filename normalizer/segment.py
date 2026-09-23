"""Крок 2 — сегментація. Один опис -> N товарних позицій (рядок = позиція).
Плюс «підвал» опису: країна виробництва, виробник, торгова марка — вони спільні
для всіх позицій декларації.

Регулярні вирази можна перекрити з `parse.yaml` профілю через `configure()`.
Без файлу лишаються типові правила української митниці (пілот).
`mode: single` — один рядок джерела = одна позиція (накладні, прайси)."""
import re

MODE = "multi"

SPLIT = re.compile(r";|\n|\.(?=[А-ЯІЇЄA-Z])|(?<=\d)\s*;\s*")
FOOTER_CUT = re.compile(r"(Кра[їi]на\s*виробництва|Виробник\s*[:\s]|Тор[гr]\w*\s*марка)", re.I)

RE_COUNTRY_CODE = re.compile(r"Кра[їi]на\s*виробництва\s*[:\-]?\s*([A-ZА-ЯІЇЄ]{2})\b", re.I)
RE_COUNTRY_NAME = re.compile(r"Кра[їi]на\s*виробництва\s*[:\-]?\s*([А-ЯІЇЄа-яіїєʼ'\- ]{4,25})", re.I)
RE_PRODUCER = re.compile(
    r"Виробник\s*[:\-]?\s*(.+?)(?:\s*[,;.]?\s*(?:Кра[їi]на\s*виробництва|Тор[гr]\w*\s*марка)|$)",
    re.I | re.S)
RE_TM = re.compile(r"Тор[гr]\w*\s*марка\s*[:\-]?\s*[\"«]?([^\"».;]{2,60})", re.I)

_QTY_TAIL = re.compile(
    r"[-–—]?\s*([\d][\d\s]*[.,]?\d*)\s*"
    r"(упаков\w*|штук\w*|шт\.?|рул\w*|плит\w*|пач\w*|пал\w*|"
    r"м\s*3|м\.?\s*куб\w*|м\s*2|м\.?\s*кв\.?\w*|м\.?\s*п\.?)\b", re.I)


def footer(text):
    out = {}
    m = RE_COUNTRY_CODE.search(text)
    if m:
        out["country_code"] = m.group(1).upper()
    else:
        m = RE_COUNTRY_NAME.search(text)
        if m:
            out["country_name"] = m.group(1).strip()
    m = RE_PRODUCER.search(text)
    if m:
        out["producer"] = re.sub(r"\s+", " ", m.group(1)).strip(" .,:;\"'")[:120]
    m = RE_TM.search(text)
    if m:
        out["trademark"] = m.group(1).strip()
    return out


NOISE = re.compile(
    r"(ТУ\s*У\b|ДСТУ|ГОСТ|\bEN\s*\d{3}|ХІМІЧНИЙ\s*СКЛАД|ВМІСТ\s*ОКСИД|МАС\.?\s*%|"
    r"НОМЕР\s*ПАРТІ|ДЕКЛАРАЦІ|СЕРТИФІКАТ|НЕ\s*МІСТИТЬ|ТЕПЛОПРОВІДНОСТ)", re.I)


def configure(cfg=None):
    """Підставляє regex з parse.yaml. Порожній/відсутній конфіг — типові значення."""
    global MODE, SPLIT, FOOTER_CUT, RE_COUNTRY_CODE, RE_COUNTRY_NAME, RE_PRODUCER, RE_TM, NOISE
    MODE = "multi"
    SPLIT = re.compile(r";|\n|\.(?=[А-ЯІЇЄA-Z])|(?<=\d)\s*;\s*")
    FOOTER_CUT = re.compile(r"(Кра[їi]на\s*виробництва|Виробник\s*[:\s]|Тор[гr]\w*\s*марка)", re.I)
    RE_COUNTRY_CODE = re.compile(r"Кра[їi]на\s*виробництва\s*[:\-]?\s*([A-ZА-ЯІЇЄ]{2})\b", re.I)
    RE_COUNTRY_NAME = re.compile(
        r"Кра[їi]на\s*виробництва\s*[:\-]?\s*([А-ЯІЇЄа-яіїєʼ'\- ]{4,25})", re.I)
    RE_PRODUCER = re.compile(
        r"Виробник\s*[:\-]?\s*(.+?)(?:\s*[,;.]?\s*(?:Кра[їi]на\s*виробництва|Тор[гr]\w*\s*марка)|$)",
        re.I | re.S)
    RE_TM = re.compile(r"Тор[гr]\w*\s*марка\s*[:\-]?\s*[\"«]?([^\"».;]{2,60})", re.I)
    NOISE = re.compile(
        r"(ТУ\s*У\b|ДСТУ|ГОСТ|\bEN\s*\d{3}|ХІМІЧНИЙ\s*СКЛАД|ВМІСТ\s*ОКСИД|МАС\.?\s*%|"
        r"НОМЕР\s*ПАРТІ|ДЕКЛАРАЦІ|СЕРТИФІКАТ|НЕ\s*МІСТИТЬ|ТЕПЛОПРОВІДНОСТ)", re.I)
    if not cfg:
        return
    MODE = str(cfg.get("mode") or "multi").strip().lower()
    def rx(key, current):
        raw = cfg.get(key)
        return re.compile(raw, re.I | re.S) if raw else current
    SPLIT = rx("split", SPLIT)
    FOOTER_CUT = rx("footer_cut", FOOTER_CUT)
    RE_COUNTRY_CODE = rx("country_code", RE_COUNTRY_CODE)
    RE_COUNTRY_NAME = rx("country_name", RE_COUNTRY_NAME)
    RE_PRODUCER = rx("producer", RE_PRODUCER)
    RE_TM = rx("trademark", RE_TM)
    NOISE = rx("noise", NOISE)


def parts(text):
    """Сирі фрагменти опису, ще без склеювання."""
    body = text or ""
    m = FOOTER_CUT.search(body)
    if MODE == "single":
        if m:
            body = body[:m.start()]
        body = re.sub(r"\s+", " ", body.strip(" .,:;-"))
        return [body] if len(body) >= 3 else []
    if m and m.start() > 40:
        body = body[:m.start()]
    out = []
    for p in SPLIT.split(body):
        p = re.sub(r"\s+", " ", p.strip(" .,:;-"))
        m = NOISE.search(p)
        if m:
            p = p[:m.start()].strip(" .,:;-")     # обрізаємо хвіст із ТУ/партією/хімскладом
        if len(p) < 6 or not re.search(r"\d", p):
            continue
        if not _QTY_TAIL.search(p) and not re.search(r"\d\s*[xх*.]\s*\d", p):
            continue
        out.append(p)
    return out


def assemble(fragments, is_product):
    """Склеює «хвости» з кількістю до попередньої товарної позиції.

    У деклараціях часто:  'THERMOWOOL FAS EFFECT 135 (1200.600.100ММ)'
                          'КІЛЬКІСТЬ - 89.856 М3 - 1248 ПЛИТ'
    Це одна позиція, розбита крапкою."""
    out = []
    for f in fragments:
        prod = is_product(f)
        if not prod and out and _QTY_TAIL.search(f) and not _QTY_TAIL.search(out[-1]):
            out[-1] = out[-1] + " " + f
            continue
        if not prod and not out:
            continue
        out.append(f)
    if out:
        return out
    # Нічого не впізнали. Раніше віддавався лише найдовший фрагмент — і другі,
    # треті позиції опису просто зникали з виводу. Тепер лишаємо всі, що схожі
    # на товарну позицію (є і розміри, і кількість), а якщо таких немає —
    # найінформативніший, щоб рядок не загубився.
    positions = [f for f in fragments
                 if _QTY_TAIL.search(f) and re.search(r"\d\s*[xх*.,/]\s*\d", f)]
    if positions:
        return positions
    return [max(fragments, key=len)] if fragments else []


def items(text, is_product=None):
    """Повертає фрагменти-кандидати на товарну позицію."""
    fr = parts(text)
    if is_product is None:
        return fr
    return assemble(fr, is_product)


def quantity(fragment):
    m = None
    for m in _QTY_TAIL.finditer(fragment):
        pass                                   # беремо останнє входження — це кількість позиції
    if not m:
        return None, None
    raw = m.group(1).replace(" ", "").replace(",", ".")
    try:
        val = float(raw)
    except ValueError:
        return None, None
    u = m.group(2).lower()
    if u.startswith(("упаков", "пач", "пал")):
        unit = "pack"
    elif u.startswith("рул"):
        unit = "roll"
    elif u.startswith(("шт", "штук", "плит")):
        unit = "pcs"
    elif re.match(r"м\s*3|м\.?\s*куб", u):
        unit = "m3"
    elif re.match(r"м\s*2|м\.?\s*кв", u):
        unit = "m2"
    else:
        unit = "m"
    return val, unit
