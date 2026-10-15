"""Промпти. Статична частина — у system (однакова між викликами → implicit caching Gemini),
змінна — у user-повідомленні. Жодних знань про конкретний ринок: усе приходить із конфігу."""

from __future__ import annotations

from collections.abc import Sequence

from adn.config import FieldSpec, MarketConfig

_REGEX_RULES = """\
Regex rules (apply to every pattern you write):
- Dialect: Rust `regex` crate. No lookahead/lookbehind, no backreferences.
- Matching is Unicode-aware and ALWAYS case-insensitive: never add flags like (?i).
- The pattern is searched anywhere in the text (substring search); do not wrap it in ^.*…*$.
- Generalise. Anchor on the stable words that justify the answer, not on unrelated volatile parts. \
Use word stems with alternations for inflections (e.g. `stem\\w*`); never end a stem with \\b. \
Use \\b only at word starts.
- Avoid short fragments (under 4 letters) that may occur inside unrelated words; anchor words \
at their start with \\b.
- The pattern must be as broad as is still safe: it must not match rows that would get a \
different answer.
- Never write a pattern that matches empty text (like `.*` or `a|`)."""


def filter_system(config: MarketConfig) -> str:
    return f"""\
You screen rows of a register of invoice line descriptions. Each row is one free-text description.
Decide whether the row describes the OBJECT OF STUDY below, then write ONE regex that captures \
the reason, so it also decides all similar rows at once.

OBJECT OF STUDY: {config.name}
{config.description}

Answer with JSON {{"include_pattern": string|null, "exclude_pattern": string|null}}:
- the row IS the object of study  -> include_pattern = regex, exclude_pattern = null
- the row is NOT the object of study (other goods, services, accessories, packaging, \
transport, …) -> exclude_pattern = regex, include_pattern = null
- Exactly one of them is non-null. The pattern MUST match the given row.
- An include pattern must capture the distinctive evidence that a row IS the object of study \
(do not match brand name or target user alone if that brand also sells non-target items).
- An exclude pattern must capture the distinctive evidence that a row is NOT the object of study.

{_REGEX_RULES}"""


def extract_system(config: MarketConfig, spec: FieldSpec) -> str:
    if spec.is_closed:
        values = ", ".join(f'"{v}"' for v in spec.values)
        target = (
            f"CHARACTERISTIC: {spec.name}\n"
            f"ALLOWED VALUES: {values}\n"
            "- `value` must be one of the allowed values above. If the row clearly has several of "
            'them, join them with "; " (e.g. "A; B").'
        )
    else:
        target = (
            f"CHARACTERISTIC: {spec.name}\nMEANING: {spec.hint}\n"
            "- `value` is a concrete normalised string for this row (never a regex or `$1` placeholder). "
            "Use ONE consistent format for the same kind of value across all rows "
            "(same spelling, same units, same case)."
        )
    return f"""\
You extract ONE characteristic from rows of a register of invoice line descriptions.
Each row is one free-text description of an item of the market below.

MARKET: {config.name}
{config.description}

{target}

Answer with JSON {{"pattern": string, "value": string|null}}:
- `value`: the concrete value for this row. IMPORTANT: this exact `value` will be assigned \
to EVERY row matched by `pattern`.
- `pattern`: regex that MUST match the given row and matches ONLY rows that share this exact \
`value` (you may use alternations for equivalent spellings/units of the same value). \
When `value` represents a specific number/measure, `pattern` MUST lock that specific number \
so it never matches rows with a different number.
- If the row says nothing about this characteristic, set `value` to null and make `pattern` \
match a stable, distinctive part of the row that is typical for such rows.

{_REGEX_RULES}"""


def row_prompt(text: str, similar: Sequence[str], feedback: str | None = None) -> str:
    parts = [f"ROW:\n{text}"]
    if similar:
        listing = "\n".join(f"- {s}" for s in similar)
        parts.append(
            "SIMILAR ROWS that are still undecided (context only, do not answer for them; "
            f"a good pattern generalises over those that deserve the same answer):\n{listing}"
        )
    if feedback:
        parts.append(f"YOUR PREVIOUS ANSWER WAS REJECTED: {feedback}\nReturn a corrected JSON.")
    return "\n\n".join(parts)
