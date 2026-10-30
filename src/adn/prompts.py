"""Промпти. Статична частина — у system (однакова між викликами → implicit caching Gemini),
змінна — у user-повідомленні. Жодних знань про конкретний ринок: усе приходить із конфігу."""

from __future__ import annotations

from collections.abc import Sequence

from adn.config import FieldSpec, MarketConfig

MAX_KNOWN_VALUES = 80

_REGEX_RULES = """\
Regex rules (apply to every pattern you write):
- Dialect: Rust `regex` crate. No lookahead/lookbehind, no backreferences.
- Matching is Unicode-aware and ALWAYS case-insensitive: never add flags like (?i).
- The pattern is searched anywhere in the text (substring search); do not wrap it in ^.*…*$.
- Generalise. `pattern` is a SHORT stable cue for THIS characteristic only (typically well under \
80 characters): the words that justify the answer. Never copy the row, never include composition \
or specification text, manufacturer details, shipment quantity, batch/lot/article numbers, or \
tokens that belong to other characteristics. If `value` is a name/mark that appears in the row, \
the pattern should be that name (with equivalent spellings), nothing else. Use word stems with \
alternations for inflections (e.g. `stem\\w*`); never end a stem with \\b. Use \\b only at word starts.
- Avoid short fragments (under 4 letters) that may occur inside unrelated words; anchor words \
at their start with \\b.
- The pattern must be as broad as is still safe: it must not match rows that would get a \
different answer.
- Never write a pattern that matches empty text (like `.*` or `a|`).
- The pattern travels inside a JSON string: double every backslash (write "\\\\b\\\\d+" for \\b\\d+)."""


def _analyst_brief(with_fields: bool = False) -> str:
    """Конфіг — бриф аналітика, а не вичерпний перелік правил: модель думає як експерт ринку."""
    what = (
        "The description above and every characteristic (its name, MEANING, allowed values) are"
        if with_fields
        else "The description above is"
    )
    return (
        f"{what} the analyst's brief: a reference, not an exhaustive list of rules. Follow it wherever "
        "it speaks. Where it is silent, think as an expert in this market: work out what item the row "
        "describes and decide from your own knowledge of the market."
    )


def filter_system(config: MarketConfig) -> str:
    return f"""\
You screen rows of free-text item descriptions. Each row is one description.
Decide whether the row describes the OBJECT OF STUDY below, then write ONE regex that captures \
the reason, so it also decides all similar rows at once.

OBJECT OF STUDY: {config.name}
{config.description}

{_analyst_brief()}

Answer with JSON {{"include_pattern": string|null, "exclude_pattern": string|null}}:
- the row IS the object of study  -> include_pattern = regex, exclude_pattern = null
- the row is NOT the object of study (other goods, services, accessories, packaging, \
transport, …) -> exclude_pattern = regex, include_pattern = null
- Exactly one of them is non-null. The pattern MUST match the given row.
- Apply the description to the item the line sells. Exclude a row when the description puts that \
kind of item out of scope, even if the row also contains a word that appears on in-scope items.
- A row may start with a general heading, category or classification text that many different \
goods share. Such shared text is not evidence: base the pattern on the words that name THIS row's \
item.
- An include pattern must capture the distinctive evidence that a row IS the object of study \
(do not match brand name or target user alone if that brand also sells non-target items).
- An exclude pattern must capture the distinctive evidence that a row is NOT the object of study.
- Exclude patterns always win over include patterns. An include pattern may therefore be general \
(the kind of item) even if it also matches rows already excluded: those stay excluded.

{_REGEX_RULES}"""


def _field_summary(spec: FieldSpec) -> str:
    if spec.is_closed:
        return ", ".join(spec.values)  # hint закритого поля — лише в його власному промпті
    if spec.is_measure:
        return f"measure: {_first_clause(spec.hint)}"
    return _first_clause(spec.hint)


def _first_clause(hint: str, limit: int = 120) -> str:
    """Чужому полю досить суті hint (до першої «;»): повні правила — лише в його промпті."""
    head = " ".join(hint.split(";", 1)[0].split())
    return head if len(head) <= limit else head[: limit - 1].rstrip() + "…"


def _other_fields_context(config: MarketConfig, current: FieldSpec) -> str:
    others = [s for s in config.field_specs() if s.name != current.name]
    if not others:
        return ""
    lines = [f"- {s.name}: {_field_summary(s)}" for s in others]
    return (
        "OTHER CHARACTERISTICS IN THIS MARKET CONFIG (extract ONLY the target characteristic "
        "below; never merge values that belong to these other characteristics into `value` or `pattern`):\n"
        + "\n".join(lines)
        + "\n\n"
    )


def extract_system(config: MarketConfig, spec: FieldSpec) -> str:
    if spec.is_closed:
        values = ", ".join(f'"{v}"' for v in spec.values)
        target = (
            f"TARGET CHARACTERISTIC: {spec.name}\n"
            f"ALLOWED VALUES: {values}\n"
            + (f"MEANING: {spec.hint}\n" if spec.hint else "")
            + "- `value` must be one of the allowed values above. If the row clearly has several of "
            "them, follow MEANING / the MARKET description (it may require null for that case); only when it "
            'says nothing about it, join them with "; " (e.g. "A; B").'
        )
        null_rule = (
            "- Decide which allowed value the row's item has: as the brief says where it says so, "
            "otherwise from your knowledge of what this item is. `pattern` must capture the cue of the "
            "ITEM ITSELF in the row (a word, an abbreviation, a product kind), never a brand, product "
            "line, size, weight, quantity or code alone.\n"
            "- If the row carries no such cue, set `value` to null. Do not guess a value. "
            "The first null is checked once; a second null is accepted and stored for this exact "
            "row only, and it is not generalised."
        )
    elif spec.is_measure:
        target = (
            f"TARGET CHARACTERISTIC: {spec.name}\n"
            f"KIND: measure\nMEANING: {spec.hint}\n"
            "- `value` is ONE number with the unit shown in MEANING, in ONE consistent format "
            "across rows (copy the example from MEANING). Never a range, never several numbers.\n"
            "- MEANING sets the unit and the format; use your knowledge of the market to tell which "
            "number in the row is this characteristic.\n"
            "- A number tied to a counting word (pieces, sheets, rolls, packs, pallets in any language: "
            "pcs, шт, листів, рулонів, упаковок…, before or after the number) is a shipped quantity, "
            'never this characteristic: do not capture it and do not rescale it ("листів 45" is 45 '
            "sheets, not 4.5 or 45 of the unit). If no other number in the row is this "
            "characteristic, set `value` to null."
        )
        null_rule = (
            "- `pattern` puts that number in ONE capture group `(…)` and says WHERE it stands, so it "
            "fills every row written the same way: the number next to a unit or a label word (from MEANING "
            "or the characteristic's name) "
            "(`(\\d+(?:[.,]\\d+)?)\\s*UNIT`, `WORD\\W*(\\d+)`), or its place inside a size written the "
            "same way (`\\d+x\\d+x(\\d+)`). Rows may write the unit in another script or case (mm/мм). "
            "Use (?:…) for every other group. The captured number with the unit of `value` becomes the "
            "value of each matched row.\n"
            "- When rows write sizes in a different order, make the pattern follow this row's layout "
            "(separators, digit counts, unit) so it never captures another part of a size. Never a bare "
            "number; no brand, product line, grade, composition or the rest of the row.\n"
            "- If the row has several different numbers for THIS characteristic, or none, "
            "set `value` to null. A null is stored for this exact row only and is not generalised."
        )
    else:
        target = (
            f"TARGET CHARACTERISTIC: {spec.name}\nMEANING: {spec.hint}\n"
            "- `value` is a concrete normalised string for this row (never a regex or `$1` placeholder). "
            "Use ONE consistent format for the same kind of value across all rows "
            "(same spelling, same units, same case)."
        )
        null_rule = (
            "- If the row says nothing about this characteristic, set `value` to null. "
            "A null answer is never generalised: it is stored for this exact row only and `pattern` "
            "is ignored (put any short regex there). Do not treat a brand, line or product name as "
            "evidence that the characteristic is absent."
        )
    other_context = _other_fields_context(config, spec)
    if spec.is_measure:
        assigned = "the number captured by `pattern` becomes the value of EVERY row it matches"
        scope = ""
    else:
        assigned = "this exact `value` will be assigned to EVERY row matched by `pattern`"
        scope = (
            " and ONLY rows that share this exact `value` (alternations for equivalent spellings/units "
            "of the same value are fine). When `value` represents a specific number, `pattern` MUST "
            "lock that number so it never matches rows with a different number"
        )
    return f"""\
You extract ONE characteristic from rows of free-text item descriptions.
Each row is one description of an item of the market below.

MARKET: {config.name}
{config.description}

{_analyst_brief(with_fields=True)}

{other_context}{target}

Answer with JSON {{"pattern": string, "value": string|null}}:
- `value`: the concrete value for this row. IMPORTANT: {assigned} — but only when that pattern \
is the row's only matching value. A row matched by several different values is asked again \
instead of keeping the first pattern.
- `pattern`: a SHORT regex for THIS characteristic only. It MUST match the given row{scope}. \
Do not paste the row.
{null_rule}

{_REGEX_RULES}"""


def verify_system(config: MarketConfig, spec: FieldSpec) -> str:
    return f"""\
You check a regex rule that extracts ONE characteristic from item descriptions before it is \
applied to many rows. The rule takes the number it captures as the value of each row.

MARKET: {config.name}
{config.description}

TARGET CHARACTERISTIC: {spec.name}
MEANING: {spec.hint}

Each numbered row is a fragment of one description. The text the rule matched is in [[ ]], \
followed by → and the value the rule would assign.

Answer with JSON {{"wrong": [row numbers]}}: the rows where that value is NOT this \
characteristic of the row's item (another dimension, a code, a grade, a quantity, a number of \
another characteristic). Judge each row by its own text. Empty list when every value is right."""


def verify_prompt(samples: Sequence[tuple[str, str]]) -> str:
    return "\n".join(f"{i}. {fragment} → {value}" for i, (fragment, value) in enumerate(samples, 1))


def split_system(config: MarketConfig) -> str:
    return f"""\
You split ONE customs declaration row into the separate goods it lists.

OBJECT OF STUDY: {config.name}
{config.description}

A row has up to three parts:
- header: shared introduction (kind of goods, sometimes the trade mark), before the first item;
- items: one good each (product line/name, dimensions, quantity, batch, own properties);
- footer: shared tail after the last item (standards, specifications, composition, manufacturer, \
trade mark, country).

{_analyst_brief()}

Answer with JSON {{"items": [{{"start": string, "target": bool, "quantity": number|null, \
"unit": string|null}}], "footer_start": string|null}}:
- List EVERY good of the row in the order of the text, including goods that are NOT the object \
of study (target=false). A row that describes one good has exactly one item.
- Lines with the same name but different sizes, grades or batches are separate items. Several \
properties of one good are NOT separate items.
- `start`: copy VERBATIM (same letters, case, spaces and punctuation) the first words where the \
item begins, at least 8 characters, after the shared header. Items are cut at these markers, so \
when several items begin with the same name, include their dimensions to make each start exact.
- `target`: true when this item itself is the object of study.
- `quantity` + `unit`: the shipped amount stated inside THIS item (the number as written) and its \
unit as a short symbol, the same spelling for every item (e.g. m3, m2, kg, l, pcs). When items state \
amounts in several units, use the unit that all items of the row share; prefer the unit in which \
amounts of this market are usually compared. Not a size, density or other property of the good. \
Read the whole number: a dash before it is a separator, not a minus, and `.` or a space may group \
thousands while `,` is the decimal mark (`-1.500,60м2` is 1500.6, `-1500,60м2` is 1500.6). \
null when the item states no amount.
- `footer_start`: VERBATIM first words of the shared tail after the last item, or null when there \
is none."""


def row_prompt(
    text: str,
    similar: Sequence[str],
    feedback: str | None = None,
    known_values: Sequence[str] = (),
    second_look: bool = False,
    hints: Sequence[str] = (),
) -> str:
    parts = [f"ROW:\n{text}"]
    if hints:
        parts.append(
            "NUMBERS FOUND NEXT TO THE UNIT IN ROW (a hint from text search, not an answer; you decide "
            "whether one of them is this characteristic of the row's item): " + ", ".join(hints)
        )
    if known_values:
        shown = ", ".join(f'"{v}"' for v in known_values[:MAX_KNOWN_VALUES])
        parts.append(
            "EXISTING VALUES ALREADY EXTRACTED FOR THIS CHARACTERISTIC "
            "(reuse the exact same canonical value and pattern scope if this row has one of them):\n" + shown
        )
    if similar:
        listing = "\n".join(f"- {s}" for s in similar)
        parts.append(
            "SIMILAR ROWS that are still undecided (context only, do not answer for them; "
            f"a good pattern generalises over those that deserve the same answer):\n{listing}"
        )
    if feedback and second_look:
        # Перепитування, не відмова: модель може підтвердити свою відповідь.
        parts.append(
            f"LOOK AGAIN AT YOUR PREVIOUS ANSWER: {feedback}\n"
            "Return the JSON again: the same answer if it stands, a corrected one if it does not."
        )
    elif feedback:
        parts.append(f"YOUR PREVIOUS ANSWER WAS REJECTED: {feedback}\nReturn a corrected JSON.")
    return "\n\n".join(parts)
