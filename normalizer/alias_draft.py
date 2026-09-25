"""Чернетка аліаса з тексту позиції.

Живе в рушії, бо ту саму функцію читають apply (labeling_queue) і аркуш
review_queue. Список GENERIC — кандидат у профіль ринку; поки спільний.
"""
import re

from .textnorm import fold

GENERIC = {fold(x) for x in (
    "наповнювач", "наполнитель", "пелюшки", "шампунь", "корм", "іграшка",
    "для собак", "для котів", "new", "миска", "нашийник", "ошийник",
    "пластик", "циліндр",
)}
_FIRST_DIGIT = re.compile(r"\d")
# Окремий код 3–5 цифр з пробілами, не «250мл» і не «200 г».
_ARTICLE = re.compile(
    r"(?<=\s)\d{3,5}(?=\s)(?!\s*(?:кг|г|гр|л|мл|мм|см|шт)\b)",
    re.I,
)
_SKIP_AFTER = {fold(x) for x in ("іграшка", "игрушка", "корм", "м'яка", "м’яка")}
_BAD_TAIL = re.compile(r"^(мл|мг|г|гр|кг|л|арт|шт)\b", re.I)


def clean_alias(text: str) -> str:
    # Після артикула часто лишається «(20х26» або хвіст у дужках фасування.
    t = re.sub(r"\s+", " ", str(text or ""))
    t = re.sub(r"\s*\([^)]*$", "", t)
    return t.strip(" ,./-–—(")


def _alias_ok(alias: str, raw: str) -> bool:
    key = fold(alias)
    return bool(alias) and len(key) >= 6 and key not in GENERIC and key in fold(raw)


def after_article(text: str) -> str:
    """AnimAll 0466 миска металева 420 мл → «миска металева».

    Цифра артикула стоїть між брендом і назвою, тож префікс до першої
    цифри дає голий бренд і ламає fold-in-fold, якщо склеїти бренд+слово.
    Беремо суцільний хвіст після артикула до наступної цифри (фасування).
    """
    m = _ARTICLE.search(text)
    if not m:
        return ""
    rest = text[m.end():]
    nxt = _FIRST_DIGIT.search(rest)
    tail = clean_alias(rest[: nxt.start()] if nxt else rest)
    if not tail or _BAD_TAIL.match(tail):
        return ""
    return tail


def suggest_alias(fragment: str) -> str:
    """Префікс до цифри; якщо там лише бренд/артикул — слова після коду."""
    raw = str(fragment or "").strip()
    t = re.sub(r"^New\s+", "", raw, flags=re.I)
    t = t.split(";")[0]
    m = _FIRST_DIGIT.search(t)
    head = clean_alias(t[: m.start()] if m else t)
    tail = after_article(t)
    sku = bool(m and re.match(r"\d{3,}", t[m.start():]))
    if sku and _alias_ok(tail, raw):
        first = fold(tail.split()[0]) if tail.split() else ""
        if first not in _SKIP_AFTER:
            return tail
    if _alias_ok(head, raw):
        return head
    if _alias_ok(tail, raw):
        return tail
    return ""
