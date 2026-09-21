"""Нормалізація тексту для зіставлення зі словником (project-agnostic)."""
import re

# Кириличні гомогліфи -> латиниця (бренди часто пишуть змішано)
HOMOGLYPH = str.maketrans({
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O",
    "Р": "P", "С": "C", "Т": "T", "У": "Y", "Х": "X", "І": "I", "Ї": "I",
    "З": "3", "Ь": "", "'": "", "’": "", "`": "",
})

_NONALNUM = re.compile(r"[^0-9A-ZА-ЯЁЇІЄҐ]+", re.U)
_DIGITS = re.compile(r"\d+[.,]?\d*")


def fold(s) -> str:
    """Канонічна форма для порівняння: верхній регістр, без пунктуації/пробілів,
    кириличні гомогліфи зведені до латиниці."""
    if s is None:
        return ""
    s = str(s).upper().translate(HOMOGLYPH)
    return _NONALNUM.sub("", s)


def skeleton(s) -> str:
    """Патерн фрагмента: цифри -> '#'.

    УВАГА: скелет сліпий до цифр, а цифра часто і є маркою (ROOF R30 vs ROOF R80,
    IZOVAT 30 vs IZOVAT 100). За скелетом можна ГРУПУВАТИ схожі формулювання —
    але не можна кешувати чи призначати рішення: для цього є key_exact().
    """
    if s is None:
        return ""
    return _DIGITS.sub("#", fold(s))


def key_exact(s) -> str:
    """Ключ рішення: текст без регістру й пунктуації, але з цифрами."""
    return fold(s)


def squash_spaces(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()
