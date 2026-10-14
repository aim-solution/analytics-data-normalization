"""Допис перевірених аліасів брендів у yaml ринку без повного dump."""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Any

import yaml

from adn.group import fold
from adn.keywords import MIN_ALIAS_LEN, BrandMatcher
from adn.market import Market
from adn.parse import EMPTY, FixRow

_TOKEN = re.compile(r"[^\s,;:()\[\]{}<>]+", re.U)
_KEY_LINE = re.compile(
    r"^(\s*)((?:\"(?:\\.|[^\"])*\"|'(?:\\.|[^'])*'|[^:#\n]+?))\s*:\s*(.*)$"
)

_CYR_TO_LAT: dict[str, str] = {
    "а": "a", "б": "b", "в": "v", "г": "g", "ґ": "g", "д": "d", "е": "e", "є": "ye",
    "ж": "zh", "з": "z", "и": "i", "і": "i", "ї": "yi", "й": "i", "к": "k", "л": "l",
    "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ю": "yu",
    "я": "ya", "ь": "", "ъ": "", "ы": "i", "э": "e", "ё": "yo",
}


def _translit_to_lat(s: str) -> str:
    """Транслітерує кириличний текст у латиницю для міжмовного зіставлення."""
    return "".join(_CYR_TO_LAT.get(ch, ch) for ch in s.lower() if ch.isalnum() or ch.isspace())


def _norm_phonetic(s: str) -> str:
    """Нормалізує подібні фонетичні звуки (w/v, c/k, ph/f, kh/h, y/i, j/i)."""
    return (
        s.lower()
        .replace("w", "v")
        .replace("ck", "k")
        .replace("c", "k")
        .replace("ph", "f")
        .replace("kh", "h")
        .replace("y", "i")
        .replace("j", "i")
    )


@dataclass
class AliasAdd:
    field: str
    brand: str
    alias: str


@dataclass
class Skip:
    field: str
    brand: str
    representative: str
    reason: str


@dataclass
class SyncReport:
    added: list[AliasAdd] = field(default_factory=list)
    skipped: list[Skip] = field(default_factory=list)

    @property
    def added_count(self) -> int:
        return len(self.added)

    @property
    def skipped_count(self) -> int:
        return len(self.skipped)


def _ratio(a: str, b: str) -> float:
    try:
        from rapidfuzz import fuzz
        return fuzz.ratio(a, b) / 100.0
    except ImportError:
        return difflib.SequenceMatcher(None, a, b).ratio()


def _words(text: str) -> list[str]:
    out = []
    for raw in _TOKEN.findall(text or ""):
        tok = raw.strip(".,;:!?«»\"'[]{}<>()")
        if tok:
            out.append(tok)
    return out


def extract_alias(
    text: str,
    brand: str,
    cutoff: float = 0.86,
    known_aliases: list[str] | None = None,
) -> str | None:
    """Вікно 1–3 слів, fold/фонетика якого збігається з брендом/аліасом або схожий ≥ cutoff."""
    tokens = _words(text)
    if not tokens:
        return None

    targets: list[tuple[str, str, float]] = []
    b_fold = fold(brand)
    b_ph = _norm_phonetic(_translit_to_lat(brand))
    if len(b_fold) >= MIN_ALIAS_LEN:
        targets.append((b_fold, b_ph, 1.0))

    for a in (known_aliases or []):
        af = fold(a)
        aph = _norm_phonetic(_translit_to_lat(a))
        if len(af) >= MIN_ALIAS_LEN and af != b_fold and af not in [t[0] for t in targets]:
            targets.append((af, aph, 0.95))

    # Для багатослівних брендів перевіряємо також префікси слів довжиною >= 4
    b_words = _words(brand)
    if len(b_words) > 1:
        for k in range(len(b_words) - 1, 0, -1):
            sub = " ".join(b_words[:k])
            sub_f = fold(sub)
            sub_ph = _norm_phonetic(_translit_to_lat(sub))
            if len(sub_f) >= 4 and sub_f not in [t[0] for t in targets]:
                targets.append((sub_f, sub_ph, 0.85))

    exact: tuple[float, int, int, str] | None = None
    fuzzy: tuple[float, int, int, str] | None = None

    for n in range(1, 4):
        for i in range(len(tokens) - n + 1):
            window = " ".join(tokens[i:i + n])
            wfold = fold(window)
            if len(wfold) < MIN_ALIAS_LEN:
                continue
            w_ph = _norm_phonetic(_translit_to_lat(window))

            for target_fold, target_ph, weight in targets:
                if wfold == target_fold:
                    cand = (1.0 * weight, n, -i, window)
                    if exact is None or cand > exact:
                        exact = cand
                    continue

                if len(w_ph) >= 3 and len(target_ph) >= 3 and w_ph == target_ph:
                    cand = (0.98 * weight, n, -i, window)
                    if exact is None or cand > exact:
                        exact = cand
                    continue

                score = max(_ratio(wfold, target_fold), _ratio(w_ph, target_ph))
                if score >= cutoff:
                    cand = (score * weight, n, -i, window)
                    if fuzzy is None or cand > fuzzy:
                        fuzzy = cand

    if exact:
        return exact[3]
    if fuzzy:
        return fuzzy[3]
    return None


def _skip(report: SyncReport, field: str, brand: str, text: str, reason: str):
    report.skipped.append(Skip(field=field, brand=brand, representative=text, reason=reason))


def propose_aliases(market: Market, fixes: dict[str, FixRow], llm: Any = None) -> SyncReport:
    report = SyncReport()
    for f in market.fields:
        if f.kind != "brand":
            continue
        known = {str(b): list(aliases) for b, aliases in (f.known or {}).items()}
        matcher = BrandMatcher(known)
        for row in fixes.values():
            raw = row.fields.get(f.name)
            if raw in EMPTY:
                continue
            brand = str(raw).strip()
            text = row.representative or ""
            if not brand:
                continue
            hit, _ = matcher.match(text)
            if hit == brand:
                _skip(report, f.name, brand, text, "вже відомо")
                continue
            if hit is not None and hit != brand:
                _skip(report, f.name, brand, text, "чужий аліас")
                continue
            alias = extract_alias(text, brand, matcher.cutoff, known_aliases=known.get(brand))
            if not alias and llm and getattr(llm, "name", "none") not in {"none", "noop", None}:
                # Спроба виявити суббренд/лінійку за допомогою LLM
                prompt = (
                    f"Товарний опис: {text}\n"
                    f"Цільовий бренд: {brand}\n"
                    "Вкажи точну назву торгової марки, суббренду або лінійки з опису товару, яка відповідає цільовому бренду.\n"
                    "Поверни виключно JSON: {\"alias\": \"знайдена_назва\"} або {\"alias\": \"\"} якщо немає."
                )
                res = llm.generate_json(prompt) if hasattr(llm, "generate_json") else None
                if res and isinstance(res, dict):
                    cand = str(res.get("alias") or "").strip()
                    if cand and len(cand) >= 2 and cand.lower() in text.lower():
                        alias = cand

            if not alias:
                _skip(report, f.name, brand, text, "немає схожого слова")
                continue
            owner = matcher.exact.get(fold(alias))
            if owner and owner != brand:
                _skip(report, f.name, brand, text, "чужий аліас")
                continue
            if owner == brand or any(fold(a) == fold(alias) for a in known.get(brand, [])):
                _skip(report, f.name, brand, text, "вже відомо")
                continue
            known.setdefault(brand, [])
            known[brand].append(alias)
            matcher = BrandMatcher(known)
            report.added.append(AliasAdd(field=f.name, brand=brand, alias=alias))
    return report


def _unquote(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in {'"', "'"}:
        inner = s[1:-1]
        if s[0] == '"':
            return inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner.replace("\\'", "'")
    return s


def _parse_key_line(line: str) -> tuple[str, str, str] | None:
    if not line.strip() or line.lstrip().startswith("#"):
        return None
    m = _KEY_LINE.match(line.rstrip("\n"))
    if not m:
        return None
    return m.group(1), _unquote(m.group(2).strip()), m.group(3)


def _yaml_doc(value) -> str:
    dumped = yaml.safe_dump(value, allow_unicode=True).strip()
    if dumped.endswith("..."):
        dumped = dumped[:-3].strip()
    return dumped


def _yaml_key(value: str) -> str:
    line = yaml.safe_dump({value: 1}, allow_unicode=True).splitlines()[0]
    return line[: line.rfind(":")].strip()


def _yaml_flow_item(value: str) -> str:
    dumped = _yaml_doc(value)
    if dumped.startswith(("|", ">")):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return dumped


def _append_flow_list(line: str, alias: str) -> str:
    start = line.rfind("[")
    end = line.rfind("]")
    if start < 0 or end < start:
        return line
    inner = line[start + 1:end].strip()
    item = _yaml_flow_item(alias)
    new_inner = item if not inner else f"{inner}, {item}"
    return line[: start + 1] + new_inner + line[end:]


def _block_end(lines: list[str], start: int, indent: str) -> int:
    i = start + 1
    while i < len(lines):
        raw = lines[i]
        if not raw.strip():
            i += 1
            continue
        cur = raw[: len(raw) - len(raw.lstrip(" "))]
        if raw.lstrip().startswith("#"):
            i += 1
            continue
        if len(cur) <= len(indent):
            return i
        i += 1
    return len(lines)


def _find_fields_start(lines: list[str]) -> int | None:
    for i, line in enumerate(lines):
        parsed = _parse_key_line(line)
        if parsed and parsed[1] == "fields" and len(parsed[0]) == 0:
            return i
    return None


def _find_field_block(lines: list[str], field_name: str) -> tuple[int, int, str] | None:
    fields_i = _find_fields_start(lines)
    if fields_i is None:
        return None
    parent = _parse_key_line(lines[fields_i])
    if parent is None:
        return None
    end = _block_end(lines, fields_i, parent[0])
    child_indent = None
    i = fields_i + 1
    while i < end:
        parsed = _parse_key_line(lines[i])
        if parsed is None:
            i += 1
            continue
        indent, key, _rest = parsed
        if child_indent is None and len(indent) > len(parent[0]):
            child_indent = indent
        if child_indent is not None and indent == child_indent and key == field_name:
            return i, _block_end(lines, i, indent), indent
        i += 1
    return None


def _find_known_block(lines: list[str], field_start: int, field_end: int, field_indent: str):
    i = field_start + 1
    while i < field_end:
        parsed = _parse_key_line(lines[i])
        if parsed is None:
            i += 1
            continue
        indent, key, rest = parsed
        if len(indent) <= len(field_indent):
            break
        if key == "known":
            return i, _block_end(lines, i, indent), indent, rest
        i += 1
    return None


def _brand_line_index(lines: list[str], known_start: int, known_end: int, known_indent: str, brand: str) -> int | None:
    i = known_start + 1
    while i < known_end:
        parsed = _parse_key_line(lines[i])
        if parsed is None:
            i += 1
            continue
        indent, key, _rest = parsed
        if len(indent) <= len(known_indent):
            break
        if key == brand:
            return i
        i += 1
    return None


def _child_indent(lines: list[str], parent_start: int, parent_end: int, parent_indent: str) -> str:
    i = parent_start + 1
    while i < parent_end:
        parsed = _parse_key_line(lines[i])
        if parsed and len(parsed[0]) > len(parent_indent):
            return parsed[0]
        i += 1
    return parent_indent + "  "


def apply_aliases(path, additions: list[AliasAdd]) -> None:
    text = path.read_text(encoding="utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    had_trailing = text.endswith(("\n", "\r\n"))
    for add in additions:
        _apply_one(lines, add)
    out = newline.join(lines)
    if had_trailing:
        out += newline
    path.write_text(out, encoding="utf-8")


def _apply_one(lines: list[str], add: AliasAdd) -> None:
    found = _find_field_block(lines, add.field)
    if found is None:
        raise ValueError(f"у yaml немає поля {add.field!r}")
    field_start, field_end, field_indent = found
    known = _find_known_block(lines, field_start, field_end, field_indent)
    if known is None:
        insert_at = field_end
        known_indent = field_indent + "  "
        child = known_indent + "  "
        lines.insert(insert_at, f"{known_indent}known:")
        lines.insert(
            insert_at + 1,
            f"{child}{_yaml_key(add.brand)}: [{_yaml_flow_item(add.alias)}]",
        )
        return
    known_start, known_end, known_indent, _rest = known
    known_line = lines[known_start]
    cleaned_known = re.sub(r":\s*(?:\{\}|null|~)(?=\s*(?:#|$))", ":", known_line)
    if cleaned_known != known_line:
        lines[known_start] = cleaned_known
    brand_i = _brand_line_index(lines, known_start, known_end, known_indent, add.brand)
    if brand_i is not None:
        line = lines[brand_i]
        if "[" in line and "]" in line:
            lines[brand_i] = _append_flow_list(line, add.alias)
            return
        parsed = _parse_key_line(line)
        brand_indent = parsed[0] if parsed else known_indent + "  "
        brand_end = _block_end(lines, brand_i, brand_indent)
        child = _child_indent(lines, brand_i, brand_end, brand_indent)
        lines.insert(brand_end, f"{child}- {_yaml_flow_item(add.alias)}")
        return
    child = _child_indent(lines, known_start, known_end, known_indent)
    lines.insert(known_end, f"{child}{_yaml_key(add.brand)}: [{_yaml_flow_item(add.alias)}]")


def sync_market_yaml(market: Market, fixes: dict[str, FixRow], llm: Any = None) -> SyncReport:
    report = propose_aliases(market, fixes, llm=llm)
    if report.added:
        apply_aliases(market.path, report.added)
    return report
