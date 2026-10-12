"""Нормалізація тексту і кластери: рядок → текст → скелет (цифри → #)."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field

HOMOGLYPH = str.maketrans({
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O",
    "Р": "P", "С": "C", "Т": "T", "У": "Y", "Х": "X", "І": "I", "Ї": "I",
    "З": "3", "Ь": "", "'": "", "’": "", "`": "",
})

_NONALNUM = re.compile(r"[^0-9A-ZА-ЯЁЇІЄҐ]+", re.U)
_DIGITS = re.compile(r"\d+[.,]?\d*")


def fold(s) -> str:
    """Канонічна форма: верхній регістр, без пунктуації, гомогліфи → латиниця."""
    if s is None:
        return ""
    s = str(s).upper().translate(HOMOGLYPH)
    return _NONALNUM.sub("", s)


def skeleton(s) -> str:
    """Патерн фрагмента: цифри → #. Групує схожі формулювання, рішення не кешує."""
    if s is None:
        return ""
    return _DIGITS.sub("#", fold(s))


def key_exact(s) -> str:
    return fold(s)


def squash_spaces(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


@dataclass
class TextStat:
    key: str
    sample: str
    count: int = 0
    cluster: str = ""
    sample_len: int = 0


@dataclass
class Cluster:
    key: str
    representative: str
    count: int
    texts: list[str] = field(default_factory=list)


def add_text(texts: dict[str, TextStat], raw: str) -> TextStat:
    """Додає фрагмент до індексу унікальних текстів. Повертає запис."""
    raw = squash_spaces(raw)
    key = fold(raw)
    if not key:
        key = "_"
    item = texts.get(key)
    if item is None:
        item = TextStat(key=key, sample=raw, count=0, cluster=skeleton(raw), sample_len=len(raw))
        texts[key] = item
    item.count += 1
    if len(raw) > item.sample_len:
        item.sample = raw
        item.sample_len = len(raw)
        item.cluster = skeleton(raw)
    return item


def build_clusters(texts: dict[str, TextStat]) -> list[Cluster]:
    """Кластери за скелетом, від найбільшого обсягу."""
    buckets: dict[str, list[TextStat]] = defaultdict(list)
    for item in texts.values():
        buckets[item.cluster or "_"].append(item)
    out: list[Cluster] = []
    for skel, members in buckets.items():
        members.sort(key=lambda t: (-t.count, -t.sample_len))
        out.append(Cluster(
            key=skel,
            representative=members[0].sample,
            count=sum(m.count for m in members),
            texts=[m.key for m in members],
        ))
    out.sort(key=lambda c: (-c.count, c.key))
    return out
