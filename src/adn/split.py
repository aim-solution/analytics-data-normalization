"""Поділ опису на товарні позиції. Вмикається, коли split не false."""
from __future__ import annotations

import re

from adn.group import squash_spaces

SPLIT_DEFAULT = re.compile(r";|\n|\.(?=[А-ЯІЇЄA-Z])|(?<=\d)\s*;\s*")
FOOTER_CUT_DEFAULT = re.compile(
    r"(Кра[їi]на\s*виробництва|Виробник\s*[:\s]|Тор[гr]\w*\s*марка)", re.I)
NOISE_DEFAULT = re.compile(
    r"(ТУ\s*У\b|ДСТУ|ГОСТ|\bEN\s*\d{3}|ХІМІЧНИЙ\s*СКЛАД|ВМІСТ\s*ОКСИД|МАС\.?\s*%|"
    r"НОМЕР\s*ПАРТІ|ДЕКЛАРАЦІ|СЕРТИФІКАТ|НЕ\s*МІСТИТЬ|ТЕПЛОПРОВІДНОСТ)", re.I)
_QTY_TAIL = re.compile(
    r"[-–—]?\s*([\d][\d\s]*[.,]?\d*)\s*"
    r"(упаков\w*|штук\w*|шт\.?|рул\w*|плит\w*|пач\w*|пал\w*|"
    r"м\s*3|м\.?\s*куб\w*|м\s*2|м\.?\s*кв\.?\w*|м\.?\s*п\.?)\b", re.I)


class Splitter:
    def __init__(self, cfg=None):
        if cfg is False or cfg is None:
            self.mode = "single"
            self.split = SPLIT_DEFAULT
            self.footer_cut = None
            self.noise = NOISE_DEFAULT
            return
        if cfg is True:
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        self.mode = str(cfg.get("mode") or ("multi" if cfg is not False else "single")).strip().lower()
        raw_split = cfg.get("split")
        self.split = re.compile(raw_split, re.I) if raw_split else SPLIT_DEFAULT
        raw_cut = cfg.get("footer_cut")
        if raw_cut:
            self.footer_cut = re.compile(raw_cut, re.I | re.S)
        elif self.mode == "multi":
            self.footer_cut = FOOTER_CUT_DEFAULT
        else:
            self.footer_cut = None
        raw_noise = cfg.get("noise")
        self.noise = re.compile(raw_noise, re.I) if raw_noise else NOISE_DEFAULT

    def fragments(self, text: str) -> list[str]:
        body = text or ""
        m = self.footer_cut.search(body) if self.footer_cut else None
        if self.mode == "single":
            if m:
                body = body[:m.start()]
            body = squash_spaces(body.strip(" .,:;-"))
            return [body] if len(body) >= 3 else ([] if not (text or "").strip() else [squash_spaces(text)])
        if m and m.start() > 40:
            body = body[:m.start()]
        out = []
        for p in self.split.split(body):
            p = squash_spaces(p.strip(" .,:;-"))
            n = self.noise.search(p)
            if n:
                p = p[:n.start()].strip(" .,:;-")
            if len(p) < 6 or not re.search(r"\d", p):
                continue
            if not _QTY_TAIL.search(p) and not re.search(r"\d\s*[xх*.]\s*\d", p):
                continue
            out.append(p)
        if out:
            return _assemble(out)
        return [squash_spaces(text or "")] if str(text or "").strip() else []


def _assemble(fragments: list[str]) -> list[str]:
    out = []
    for f in fragments:
        looks = bool(_QTY_TAIL.search(f) and re.search(r"\d\s*[xх*.,/]\s*\d", f))
        if not looks and out and _QTY_TAIL.search(f) and not _QTY_TAIL.search(out[-1]):
            out[-1] = out[-1] + " " + f
            continue
        out.append(f)
    if out:
        return out
    positions = [f for f in fragments
                 if _QTY_TAIL.search(f) and re.search(r"\d\s*[xх*.,/]\s*\d", f)]
    if positions:
        return positions
    return [max(fragments, key=len)] if fragments else []
