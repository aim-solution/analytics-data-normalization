"""Ключові слова і відомі бренди з файла ринку."""
from __future__ import annotations

import difflib
import re

from adn.group import fold
from adn.market import Field

MIN_ALIAS_LEN = 3


class BrandMatcher:
    def __init__(self, known: dict[str, list[str]], fuzzy_cutoff=0.86):
        exact = {}
        for brand, aliases in (known or {}).items():
            names = list(aliases) + [brand]
            for alias in names:
                k = fold(alias)
                if len(k) >= MIN_ALIAS_LEN:
                    exact[k] = brand
        self.exact = exact
        self.keys = sorted(exact, key=len, reverse=True)
        self.cutoff = fuzzy_cutoff

    def match(self, fragment: str) -> tuple[str | None, str | None]:
        f = fold(fragment)
        if not f:
            return None, None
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
            return self.exact[best[2]], "keyword"
        head = fold(re.split(r"\d{2,}", fragment)[0])
        if len(head) >= 5:
            try:
                from rapidfuzz import fuzz, process
                hit = process.extractOne(
                    head, self.keys, scorer=fuzz.ratio, score_cutoff=self.cutoff * 100)
                if hit:
                    return self.exact[hit[0]], "keyword"
            except ImportError:
                hit = difflib.get_close_matches(head, self.keys, n=1, cutoff=self.cutoff)
                if hit:
                    return self.exact[hit[0]], "keyword"
        return None, None


def apply_keywords(fragment: str, fields: list[Field]) -> tuple[dict, dict, list[str]]:
    values, sources, checks = {}, {}, []
    text = fragment or ""
    for f in fields:
        if f.kind in {"weight_kg", "volume_l", "dims", "thickness_mm", "length_m",
                      "pack_count", "color_ral", "section", "quantity"}:
            continue
        if f.kind == "brand":
            matcher = getattr(f, "_matcher", None)
            if matcher is None:
                matcher = BrandMatcher(f.known)
                f._matcher = matcher
            hit, src = matcher.match(text)
            if hit:
                values[f.name] = hit
                sources[f.name] = src
            continue
        if f.compiled:
            for rx, value in f.compiled:
                if rx.search(text):
                    values[f.name] = value
                    sources[f.name] = "keyword"
                    break
    return values, sources, checks
