"""Чернетка keywords для полів kind=values з пари «опис + мітка» еталону.

Жодних словників предметної області: основа лишається, лише якщо вона
статистично відрізняє одну мітку від інших у цьому ж полі і не тримається
на одному бренді.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

_TOKEN = re.compile(r"[^\W\d_]{3,}", re.U)
_STOP = frozenset({
    "для", "та", "або", "and", "the", "with", "без", "від", "при", "що", "як",
    "цей", "ця", "ці", "під", "над", "про", "товар", "послуг", "послуга",
    "назва", "опис", "код", "упаков", "упаковка",
})

MIN_PRECISION = 0.80
LABEL_PRECISION = 0.90
DOMINANT_SHARE = 0.98
MIN_LABEL_SHARE = 0.005
MIN_LABEL_RECALL = 0.15
BRAND_SHARE = 0.80
MAX_STEMS = 12
MAX_SAMPLES = 3
_PREFIX_LEN = 6


@dataclass
class ValueKeywordResult:
    keywords: dict[str, str] = field(default_factory=dict)
    default: str | None = None
    labeled: int = 0
    per_label: dict[str, tuple[int, int]] = field(default_factory=dict)
    uncovered_labels: list[str] = field(default_factory=list)
    samples: dict[str, list[str]] = field(default_factory=dict)
    note: str = ""
    warning: str = ""


def induce_value_keywords(
    pairs,
    extra_stems: dict[str, list[str]] | None = None,
) -> ValueKeywordResult:
    """pairs — ітерабельне (опис, мітка, бренд або порожньо)."""
    prepared, label_n, samples = _prepare(pairs)
    total = sum(label_n.values())
    if total == 0:
        return ValueKeywordResult()

    default = _dominant(label_n, total)
    usable = [lab for lab, n in label_n.most_common() if n >= _min_label_n(total)]
    keyword_labels = [lab for lab in usable if lab != default]
    extras = _clean_extras(extra_stems, set(keyword_labels))

    chosen: dict[str, list[str]] = {}
    if len(usable) >= 2 and keyword_labels:
        stem_df = _count_stems(prepared, extras)
        chosen = _select_stems(stem_df, label_n, keyword_labels)
        chosen = _brand_filter(
            chosen, prepared, label_n, _brand_count(prepared), stem_df,
        )
        chosen = _refine(chosen, prepared)

    return _pack(chosen, prepared, label_n, usable, default, samples, total)


def _prepare(pairs) -> tuple[list[tuple[list[str], str, str]], Counter, dict[str, list[str]]]:
    label_n: Counter[str] = Counter()
    samples: dict[str, list[str]] = {}
    prepared: list[tuple[list[str], str, str]] = []
    for desc, label, brand in pairs:
        text = str(desc or "").strip()
        lab = str(label or "").strip()
        if not lab:
            continue
        label_n[lab] += 1
        if text and len(samples.get(lab, ())) < MAX_SAMPLES and text not in samples.get(lab, ()):
            samples.setdefault(lab, []).append(text[:180])
        prepared.append((_tokens(text), lab, str(brand or "").strip()))
    return prepared, label_n, samples


def _tokens(text: str) -> list[str]:
    out = []
    for match in _TOKEN.finditer(text):
        tok = match.group(0).lower().replace("'", "").replace("’", "")
        if len(tok) < 3 or tok in _STOP:
            continue
        out.append(tok[:24])
    return out


def _min_label_n(total: int) -> int:
    return max(3, int(MIN_LABEL_SHARE * total + 0.999))


def _min_support(label_n: int) -> int:
    return max(4, min(400, int(0.02 * label_n)))


def _dominant(label_n: Counter, total: int) -> str | None:
    lab, n = label_n.most_common(1)[0]
    if n / total >= DOMINANT_SHARE:
        return lab
    return None


def _clean_extras(extra_stems: dict[str, list[str]] | None, allowed: set[str]) -> set[str]:
    found: set[str] = set()
    for lab, stems in (extra_stems or {}).items():
        if lab not in allowed:
            continue
        for raw in stems or []:
            stem = _norm_stem(raw)
            if stem:
                found.add(stem)
    return found


def _norm_stem(raw: str) -> str | None:
    chars = []
    for ch in str(raw).strip().lower().replace("'", "").replace("’", ""):
        if ch.isalpha():
            chars.append(ch)
    stem = "".join(chars)
    if len(stem) < 3 or len(stem) > 24 or stem in _STOP:
        return None
    return stem


def _row_stems(tokens: list[str], extras: set[str]) -> set[str]:
    stems: set[str] = set()
    for tok in tokens:
        limit = min(len(tok), _PREFIX_LEN)
        for i in range(3, limit + 1):
            pref = tok[:i]
            if pref not in _STOP:
                stems.add(pref)
        if len(tok) > _PREFIX_LEN:
            stems.add(tok)
        for extra in extras:
            if tok.startswith(extra):
                stems.add(extra)
    return stems


def _count_stems(prepared, extras: set[str]) -> dict[str, Counter]:
    stem_df: dict[str, Counter] = defaultdict(Counter)
    for tokens, lab, _brand in prepared:
        for stem in _row_stems(tokens, extras):
            stem_df[stem][lab] += 1
    return stem_df


def _select_stems(
    stem_df: dict[str, Counter],
    label_n: Counter,
    keyword_labels: list[str],
) -> dict[str, list[str]]:
    allowed = set(keyword_labels)
    per_label: dict[str, list[tuple[str, float, int]]] = defaultdict(list)
    for stem, by_lab in stem_df.items():
        den = sum(by_lab.values())
        if den <= 0:
            continue
        lab = max(allowed, key=lambda name: by_lab[name], default="")
        if lab not in allowed:
            continue
        support = by_lab[lab]
        if support < _min_support(label_n[lab]):
            continue
        precision = support / den
        if precision < MIN_PRECISION:
            continue
        recall = support / label_n[lab]
        per_label[lab].append((stem, recall, support))

    chosen: dict[str, list[str]] = {}
    for lab, items in per_label.items():
        kept = _collapse_prefixes(items)
        ranked = sorted(kept, key=lambda stem: -_recall_of(stem, items))
        if ranked:
            chosen[lab] = ranked[:MAX_STEMS]
    return chosen


def _collapse_prefixes(items: list[tuple[str, float, int]]) -> list[str]:
    """У ланцюжку префіксів лишає найдовшу основу з максимальним покриттям.

    Однакове покриття лишає довшу основу. Коротша лишається лише тоді,
    коли збирає кілька словоформ і покриває строго більше рядків.
    """
    support = {stem: sup for stem, _recall, sup in items}
    kept: list[str] = []
    for stem in sorted(support, key=lambda name: (-len(name), name)):
        covered_by_longer = any(
            len(other) > len(stem)
            and other.startswith(stem)
            and support[other] == support[stem]
            for other in kept
        )
        if covered_by_longer:
            continue
        kept = [
            other for other in kept
            if not (
                other.startswith(stem)
                and support[stem] > support[other]
                and _can_replace(stem, support[stem], support[other])
            )
        ]
        kept.append(stem)
    return [
        stem for stem in kept
        if _short_prefix_ok(stem, kept, support)
    ]


def _can_replace(shorter: str, shorter_n: int, longer_n: int) -> bool:
    if len(shorter) >= 4:
        return True
    return shorter_n - longer_n >= 0.2 * shorter_n


def _short_prefix_ok(stem: str, kept: list[str], support: dict[str, int]) -> bool:
    """Основа коротша за 4 літери лишається, якщо це ціле слово, а не зріз довшого."""
    if len(stem) >= 4:
        return True
    longer = [other for other in support if len(other) > len(stem) and other.startswith(stem)]
    if not longer:
        return True
    if any(other in kept for other in longer):
        return False
    best = max(support[other] for other in longer)
    return support[stem] - best >= 0.2 * support[stem]


def _recall_of(stem: str, items: list[tuple[str, float, int]]) -> float:
    for name, recall, _support in items:
        if name == stem:
            return recall
    return 0.0


def _brand_count(prepared) -> int:
    return len({brand for _tokens, _lab, brand in prepared if brand})


def _brand_filter(
    chosen,
    prepared,
    label_n: Counter,
    n_brands: int,
    stem_df: dict[str, Counter],
) -> dict[str, list[str]]:
    if not chosen:
        return chosen
    owned = {stem: lab for lab, stems in chosen.items() for stem in stems}
    hits: dict[str, Counter] = {stem: Counter() for stem in owned}
    buckets = _by_initial(list(owned))
    for tokens, lab, brand in prepared:
        if not brand:
            continue
        seen: set[str] = set()
        for tok in tokens:
            for stem in buckets.get(tok[0], ()):
                if stem in seen or not tok.startswith(stem):
                    continue
                seen.add(stem)
                if lab == owned[stem]:
                    hits[stem][brand] += 1
    kept: dict[str, list[str]] = {}
    for lab, stems in chosen.items():
        ok = []
        for stem in stems:
            by_lab = stem_df.get(stem) or Counter()
            den = sum(by_lab.values()) or 1
            precision = by_lab[lab] / den
            if _brandish(stem, hits[stem], precision, label_n[lab], n_brands):
                continue
            ok.append(stem)
        if ok:
            kept[lab] = ok
    return kept


def _brandish(stem: str, hits: Counter, precision: float, label_rows: int, n_brands: int) -> bool:
    """Токен бренду або довга назва лінійки, яку видно лише в одному бренді."""
    if not hits or n_brands < 2:
        return False
    brand, top_n = hits.most_common(1)[0]
    total = sum(hits.values())
    if total <= 0:
        return False
    if _names_brand(stem, brand) and top_n / total >= 0.5:
        return True
    outside = total - top_n
    if top_n / total < BRAND_SHARE or outside >= 12:
        return False
    if len(stem) <= 3 and precision >= 0.98 and top_n >= 0.15 * label_rows:
        return False
    return True


def _names_brand(stem: str, brand: str) -> bool:
    from adn.sync_yaml import _norm_phonetic, _translit_to_lat

    left = stem.casefold().replace(" ", "")
    right = brand.casefold().replace(" ", "")
    if not left or not right:
        return False
    if left == right or (len(left) >= 5 and (left in right or right in left)):
        return True
    phonetic_left = _norm_phonetic(_translit_to_lat(stem))
    phonetic_right = _norm_phonetic(_translit_to_lat(brand))
    if not phonetic_left or not phonetic_right:
        return False
    if phonetic_left == phonetic_right:
        return True
    return len(phonetic_left) >= 5 and (
        phonetic_left in phonetic_right or phonetic_right in phonetic_left
    )


def _by_initial(stems: list[str]) -> dict[str, list[str]]:
    buckets: dict[str, list[str]] = defaultdict(list)
    for stem in stems:
        buckets[stem[0]].append(stem)
    return buckets


@dataclass
class _Stats:
    precision: dict[str, float]
    recall: dict[str, float]
    stem_precision: dict[str, float]
    per_label: dict[str, tuple[int, int]]
    order: list[str]


def _refine(chosen: dict[str, list[str]], prepared) -> dict[str, list[str]]:
    chosen = {lab: list(stems) for lab, stems in chosen.items()}
    for _ in range(48):
        if not chosen:
            break
        stats = _evaluate(prepared, chosen)
        if _prune_redundant(chosen, prepared, stats):
            continue
        low = [lab for lab in chosen if stats.recall.get(lab, 0.0) < MIN_LABEL_RECALL]
        if low:
            for lab in low:
                del chosen[lab]
            continue
        leaky = [lab for lab in chosen if stats.precision.get(lab, 0.0) < LABEL_PRECISION]
        if not leaky:
            break
        lab = min(leaky, key=lambda name: stats.precision.get(name, 0.0))
        stems = chosen[lab]
        if len(stems) <= 1:
            del chosen[lab]
            continue
        worst = min(stems, key=lambda stem: stats.stem_precision.get(stem, 0.0))
        stems.remove(worst)
        if not stems:
            del chosen[lab]
    return {lab: stems for lab, stems in chosen.items() if stems}


def _prune_redundant(chosen, prepared, stats: _Stats) -> bool:
    """Забирає слабку основу, якщо без неї покриття класу майже не падає."""
    pruned = False
    for lab in list(chosen):
        stems = list(chosen.get(lab) or [])
        if len(stems) < 2:
            continue
        weak = sorted(
            stems,
            key=lambda stem: (stats.stem_precision.get(stem, 1.0), -len(stem)),
        )
        for stem in weak:
            current = chosen.get(lab) or []
            if stem not in current or len(current) < 2:
                continue
            trial = dict(chosen)
            trial[lab] = [item for item in current if item != stem]
            trial_stats = _evaluate(prepared, trial)
            old = stats.recall.get(lab, 0.0)
            new = trial_stats.recall.get(lab, 0.0)
            if old - new <= 0.03 and new >= MIN_LABEL_RECALL:
                chosen[lab] = trial[lab]
                stats = trial_stats
                pruned = True
    return pruned


def _evaluate(prepared, chosen: dict[str, list[str]]) -> _Stats:
    owned = {stem: lab for lab, stems in chosen.items() for stem in stems}
    buckets = _by_initial(list(owned))
    label_n: Counter[str] = Counter()
    stem_tp: Counter[str] = Counter()
    stem_fp: Counter[str] = Counter()
    solo_tp: Counter[str] = Counter()
    solo_fp: Counter[str] = Counter()
    matched_rows: list[tuple[str, list[str]]] = []
    for tokens, lab, _brand in prepared:
        label_n[lab] += 1
        seen: set[str] = set()
        matched_labs: list[str] = []
        for tok in tokens:
            for stem in buckets.get(tok[0], ()):
                if stem in seen or not tok.startswith(stem):
                    continue
                seen.add(stem)
                owner = owned[stem]
                if owner not in matched_labs:
                    matched_labs.append(owner)
                if owner == lab:
                    stem_tp[stem] += 1
                else:
                    stem_fp[stem] += 1
        for owner in matched_labs:
            if owner == lab:
                solo_tp[owner] += 1
            else:
                solo_fp[owner] += 1
        matched_rows.append((lab, matched_labs))

    def _solo(lab: str) -> float:
        hit, wrong = solo_tp[lab], solo_fp[lab]
        return hit / (hit + wrong) if hit + wrong else 0.0

    order = sorted(
        chosen,
        key=lambda lab: (-_solo(lab), solo_tp[lab] + solo_fp[lab], lab),
    )
    tp: Counter[str] = Counter()
    fp: Counter[str] = Counter()
    for lab, matched_labs in matched_rows:
        if not matched_labs:
            continue
        pred = next(name for name in order if name in matched_labs)
        if pred == lab:
            tp[pred] += 1
        else:
            fp[pred] += 1
    precision = {}
    recall = {}
    per_label = {}
    for lab in chosen:
        hit, wrong = tp[lab], fp[lab]
        precision[lab] = hit / (hit + wrong) if hit + wrong else 0.0
        recall[lab] = hit / label_n[lab] if label_n[lab] else 0.0
        per_label[lab] = (hit, label_n[lab])
    stem_precision = {
        stem: (
            stem_tp[stem] / (stem_tp[stem] + stem_fp[stem])
            if stem_tp[stem] + stem_fp[stem] else 0.0
        )
        for stem in owned
    }
    return _Stats(precision, recall, stem_precision, per_label, order)


def _pack(chosen, prepared, label_n, usable, default, samples, total) -> ValueKeywordResult:
    stats = _evaluate(prepared, chosen) if chosen else None
    ordered = stats.order if stats else []
    keywords = {lab: _pattern(chosen[lab]) for lab in ordered}
    per_label = {
        lab: stats.per_label[lab]
        for lab in ordered
        if stats and lab in stats.per_label
    }
    uncovered = [lab for lab in usable if lab != default and lab not in keywords]
    note_parts = []
    if keywords:
        hit = sum(pair[0] for pair in per_label.values())
        base = sum(pair[1] for pair in per_label.values())
        note_parts.append(f"keywords відтворюють {hit}/{base} рядків класів із шаблоном")
    if default:
        note_parts.append(f"default «{default}» ({label_n[default] / total:.0%})")
    if uncovered:
        note_parts.append("без шаблону: " + ", ".join(uncovered))
    warning = ""
    if not keywords and not default:
        if len(usable) < 2:
            warning = "немає двох класів із достатньою кількістю рядків, щоб вивести keywords"
        else:
            warning = "немає стійких ознак опису для keywords"
    else:
        thin = [
            f"{lab} {hit}/{n}"
            for lab, (hit, n) in per_label.items()
            if n and hit / n < 0.8
        ]
        if thin:
            warning = "покриття keywords нижче 80%: " + ", ".join(thin)
    keep_samples = {
        lab: samples[lab]
        for lab, _n in label_n.most_common(8)
        if lab in samples
    }
    return ValueKeywordResult(
        keywords=keywords,
        default=default,
        labeled=total,
        per_label=per_label,
        uncovered_labels=uncovered,
        samples=keep_samples,
        note="; ".join(note_parts),
        warning=warning,
    )


def _pattern(stems: list[str]) -> str:
    ordered = sorted(stems, key=lambda stem: (len(stem), stem))
    return "|".join(rf"\b{re.escape(stem)}" for stem in ordered)
