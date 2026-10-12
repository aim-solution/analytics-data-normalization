"""Універсальні вимірники з тексту опису. Без прив'язки до ринку."""
from __future__ import annotations

import functools
import re

from adn.market import MEASURE_KINDS, Field

DEFAULT_WEIGHT_IGNORE = r"(?:в\s+)?подар"
DEFAULT_PACK_CONTAINERS = r"/\s*ящ\.?|в\s*ящ\.?|упак|пач|пал|коробк"
DEFAULT_RAL_COLORS = r"біл|сір|коричн|син|срібл|зелен|червон|чорн|жов|мат"
DEFAULT_QUANTITY_UNITS: dict[str, str] = {
    "pack": r"упаков\w*|пач\w*|пал\w*",
    "roll": r"рул\w*",
    "pcs": r"шт\.?|штук\w*|плит\w*",
    "m3": r"м\s*3|м\.?\s*куб\w*",
    "m2": r"м\s*2|м\.?\s*кв\.?\w*",
    "m": r"м\.?\s*п\.?|м\b(?!м)",
}

RE_TRIPLE_X = re.compile(
    r"(?<![\d,.])(\d{2,5})\s*[xх*/]\s*\(?\s*(?:(\d)\s*[xх*]\s*)?(\d{2,5})\s*[xх*/]\s*"
    r"\(?\s*(?:(\d)\s*[xх*]\s*)?(\d{2,5})(?!\d)", re.I)
RE_TRIPLE_DOT = re.compile(r"(?<![\d,.])(\d{2,5})[.,](\d{2,5})[.,](\d{2,5})(?!\d)")

_MASS_AFTER = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(кг|kg|грамм|грам|гр|gr|г|g)\b", re.I)
_MASS_BEFORE = re.compile(r"(?:кг|kg)\s*\.\s*(\d+(?:[.,]\d+)?)", re.I)
_GRAMS = {"г", "g", "гр", "gr", "грам", "грамм"}

_VOL = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:л|l|літр\w*|литр\w*)\b", re.I)

_MM = re.compile(r"(\d+(?:[.,]\d+)?)\s*мм\b", re.I)
_LEN_M = re.compile(r"(\d+(?:[.,]\d+)?)\s*м(?!м)", re.I)

_SECTION_LEN = re.compile(r"(\d+(?:[.,]\d+)?)\s*м(?!м)", re.I)
_SECTION_CHAIN = re.compile(
    r"\d+(?:[.,]\d+)?(?:\s*/\s*\d+(?:[.,]\d+)?)*"
    r"(?:\s*[xх×]\s*\d+(?:[.,]\d+)?(?:\s*/\s*\d+(?:[.,]\d+)?)*)+",
    re.I,
)
_SECTION_MM = re.compile(r"(\d+(?:[.,]\d+)?)\s*мм", re.I)


def _num(raw) -> float:
    return float(str(raw).replace(",", ".").replace(" ", ""))


def dimensions(fragment: str, extra: dict | None = None) -> dict | None:
    """Три числа: найменше — товщина, найбільше — довжина."""
    extra = extra or {}
    tr = extra.get("thickness_range") or [10, 400]
    wr = extra.get("width_range") or [100, 2000]
    lr = extra.get("length_range") or [200, 20000]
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


def weight_kg(fragment: str, extra: dict | None = None) -> tuple[float | None, list[str]]:
    """Остання маса в описі. Грами → кг.

    extra:
        ignore: регулярний вираз для ігнорування промо/подарунків біля маси
    """
    extra = extra or {}
    text = fragment or ""
    ignore_pat = extra.get("ignore", DEFAULT_WEIGHT_IGNORE)
    ignore_re = re.compile(rf"^\s*\)?\s*(?:(?:в|у)\s+)?(?:{ignore_pat})", re.I) if ignore_pat else None

    found = []
    for match in _MASS_AFTER.finditer(text):
        if ignore_re and ignore_re.search(text[match.end():match.end() + 24]):
            continue
        found.append((match.start(), match.group(1), match.group(2)))
    for match in _MASS_BEFORE.finditer(text):
        found.append((match.start(), match.group(1), "kg"))
    if not found:
        return None, []
    checks = []
    values = []
    for _, number, unit in found:
        value = _num(number)
        if unit.lower() in _GRAMS:
            value /= 1000
        values.append(round(value, 4))
    if len(set(values)) > 1:
        checks.append(f"кілька мас у тексті: {values}")
    return values[-1], checks


def volume_l(fragment: str, extra: dict | None = None) -> float | None:
    found = list(_VOL.finditer(fragment or ""))
    if not found:
        return None
    return round(_num(found[-1].group(1)), 4)


def pack_count(fragment: str, extra: dict | None = None) -> int | None:
    """Кількість штук в упаковці/ящику.

    extra:
        pattern: повний regex з однією групою захоплення числа
        containers: regex-список контейнерів ('ящ|упак|коробк')
    """
    extra = extra or {}
    text = fragment or ""
    custom_pattern = extra.get("pattern")
    if custom_pattern:
        m = re.search(custom_pattern, text, re.I)
        return int(m.group(1)) if m else None
    containers = extra.get("containers", DEFAULT_PACK_CONTAINERS)
    pat = rf"\(?\s*(\d+)\s*шт\.?\s*(?:{containers})"
    m = re.search(pat, text, re.I)
    return int(m.group(1)) if m else None


def color_ral(fragment: str, extra: dict | None = None) -> str | None:
    """Код кольору RAL (4 цифри).

    Шукає явний префікс RAL або 4 цифри перед назвою кольору з extra['colors'].
    """
    extra = extra or {}
    text = fragment or ""
    m = re.search(r"\bRAL[\s-]*(\d{4})\b", text, re.I)
    if m:
        return m.group(1)
    colors = extra.get("colors", DEFAULT_RAL_COLORS)
    if colors:
        m = re.search(rf"\b(\d{{4}})\s*(?:{colors})", text, re.I)
        if m:
            return m.group(1)
    return None


def thickness_mm(fragment: str, extra: dict | None = None) -> float | None:
    dims = dimensions(fragment or "", extra)
    span = dims["dim_span"] if dims else None
    for m in _MM.finditer(fragment or ""):
        if span and span[0] <= m.start() < span[1]:
            continue
        return round(_num(m.group(1)), 4)
    return float(dims["thickness"]) if dims else None


def length_m(fragment: str, extra: dict | None = None) -> float | None:
    found = list(_LEN_M.finditer(fragment or ""))
    if not found:
        return None
    return round(_num(found[-1].group(1)), 4)


@functools.lru_cache(maxsize=32)
def _compile_quantity_rules(units_tuple: tuple[tuple[str, str], ...]):
    units_map = dict(units_tuple)
    all_pats = [f"(?:{p})" for p in units_map.values()]
    rx = re.compile(
        r"[-–—]?\s*([\d][\d\s]*[.,]?\d*)\s*(" + "|".join(all_pats) + r")\b",
        re.I,
    )
    unit_res = [(name, re.compile(f"^(?:{pat})$", re.I)) for name, pat in units_map.items()]
    return rx, unit_res


def quantity(fragment: str, extra: dict | None = None) -> tuple[float | None, str | None]:
    r"""Кількість та одиниця виміру в кінці опису.

    extra:
        units: словник назва_одиниці -> regex (наприклад: {"pack": "упаков\w*", "pcs": "шт\.?"})
    """
    extra = extra or {}
    custom_units = extra.get("units")
    if custom_units and isinstance(custom_units, dict):
        merged = dict(DEFAULT_QUANTITY_UNITS)
        merged.update({str(k): str(v) for k, v in custom_units.items()})
        rules_key = tuple(sorted(merged.items()))
    else:
        rules_key = tuple(sorted(DEFAULT_QUANTITY_UNITS.items()))

    rx, unit_res = _compile_quantity_rules(rules_key)
    text = fragment or ""
    m = None
    for m in rx.finditer(text):
        pass
    if not m:
        return None, None
    try:
        val = _num(m.group(1))
    except ValueError:
        return None, None

    raw_unit = m.group(2).strip()
    matched_unit = None
    for name, unit_re in unit_res:
        if unit_re.search(raw_unit):
            matched_unit = name
            break
    return val, matched_unit or "m"


def _section_groups(chain: str) -> list[list[float]]:
    groups = []
    for part in re.split(r"\s*[xх×]\s*", chain, flags=re.I):
        nums = [_num(x) for x in part.split("/") if x.strip()]
        if nums:
            groups.append(nums)
    return groups


def _section_slots(groups: list[list[float]], length_first: bool) -> list[float] | None:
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
        others = [x for x in nums if x != web] or [web]
        bigger, smaller = max(others), min(others)
        return [web, bigger, bigger, smaller, smaller]
    if n == 3 and (nums[0] == nums[2] or nums[1] == max(nums)):
        sides = sorted((nums[0], nums[2]), reverse=True)
        return [nums[1], sides[0], sides[1], 0, 0]
    if n == 3 and nums[0] == max(nums):
        return [nums[0], nums[1], nums[1], nums[2], nums[2]]
    return None


def section_fields(fragment: str, extra: dict) -> dict:
    text = fragment or ""
    shape = ""
    shapes = extra.get("shapes") or {}
    if isinstance(shapes, list):
        pairs = [(opt.get("pattern") or "", opt.get("value") or "") for opt in shapes]
    else:
        pairs = [(pat, val) for val, pat in shapes.items()]
    for pat, val in pairs:
        if pat and re.search(pat, text, re.I):
            shape = val
            break
    if not shape:
        return {}
    paren = re.search(r"\(([^)]*)\)", text)
    body = paren.group(1) if paren else ""
    length_m_val = None
    length_at = None
    len_m = _SECTION_LEN.search(body)
    if len_m:
        length_m_val = _num(len_m.group(1))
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
        thick_m = round(_num(mm.group(1)) / 1000, 6)
    out = {}
    if extra.get("type_column"):
        out[extra["type_column"]] = extra.get("type_value") or ""
    if extra.get("shape_column"):
        out[extra["shape_column"]] = shape
    if length_m_val is not None and extra.get("length_column"):
        out[extra["length_column"]] = round(length_m_val, 4)
    if thick_m is not None and extra.get("thickness_column"):
        out[extra["thickness_column"]] = thick_m
    dim_cols = extra.get("dims") or []
    if slots:
        for col, mm_val in zip(dim_cols, slots):
            out[col] = round(mm_val / 1000, 6)
    return out


def apply_measures(fragment: str, fields: list[Field]) -> tuple[dict, dict, list[str]]:
    """Повертає (значення, джерела, перевірки) для вимірників."""
    values, sources, checks = {}, {}, []
    for f in fields:
        if f.kind not in MEASURE_KINDS:
            continue
        if f.kind == "weight_kg":
            val, extra_checks = weight_kg(fragment, f.extra)
            checks.extend(extra_checks)
            if val is not None:
                values[f.name] = val
                sources[f.name] = "rule"
        elif f.kind == "volume_l":
            val = volume_l(fragment, f.extra)
            if val is not None:
                values[f.name] = val
                sources[f.name] = "rule"
        elif f.kind == "pack_count":
            val = pack_count(fragment, f.extra)
            if val is not None:
                values[f.name] = val
                sources[f.name] = "rule"
        elif f.kind == "color_ral":
            val = color_ral(fragment, f.extra)
            if val is not None:
                values[f.name] = val
                sources[f.name] = "rule"
        elif f.kind == "thickness_mm":
            val = thickness_mm(fragment, f.extra)
            if val is not None:
                values[f.name] = val
                sources[f.name] = "rule"
        elif f.kind == "length_m":
            val = length_m(fragment, f.extra)
            if val is not None:
                values[f.name] = val
                sources[f.name] = "rule"
        elif f.kind == "quantity":
            val, unit = quantity(fragment, f.extra)
            if val is not None:
                values[f.name] = val
                sources[f.name] = "rule"
                unit_col = f.extra.get("unit_column", "Quantity unit")
                values[unit_col] = unit
                sources[unit_col] = "rule"
        elif f.kind == "dims":
            dims = dimensions(fragment, f.extra)
            if dims:
                mapping = {
                    "thickness": f.extra.get("thickness") or "Thickness, mm",
                    "width": f.extra.get("width") or "Width, mm",
                    "length": f.extra.get("length") or "Length, mm",
                }
                for role, col in mapping.items():
                    values[col] = dims[role]
                    sources[col] = "rule"
        elif f.kind == "section":
            row = section_fields(fragment, f.extra)
            for col, val in row.items():
                values[col] = val
                sources[col] = "rule"
    return values, sources, checks
