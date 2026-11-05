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
        "describes and decide from your own knowledge of the market.\n"
        "Rows are raw free text: expect typos, merged or split words, mixed alphabets and languages, "
        "abbreviations and shared boilerplate. Read them the way an expert would, by meaning."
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
- An exclude pattern must capture the distinctive evidence that a row is NOT the object of study: \
name the out-of-scope item itself, not a word that in-scope items may also mention as a feature, \
coating, part, packaging or material — such an exclude would remove them too.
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
            + "- `value` is one of the allowed values, decided from what the row's item is (the brief "
            "first, then your knowledge of the market). If the row clearly has several and the brief "
            'says nothing about that case, join them with "; ". null when the row gives no basis.'
        )
    elif spec.is_measure:
        target = (
            f"TARGET CHARACTERISTIC: {spec.name}\n"
            f"KIND: measure\nMEANING: {spec.hint}\n"
            "- `value` is ONE number in the unit and format shown in MEANING. null when the row has no "
            "such number or several different ones for the item.\n"
            "- `pattern` captures that number in exactly ONE group `(…)` (other groups `(?:…)`) and "
            "describes where it stands, so it fills every row written the same way and nothing else.\n"
            "- If the row writes the number in another unit than MEANING (grams for kilograms, metres "
            "for millimetres…), capture it as written and set `scale` so that captured × scale = value. "
            "Otherwise leave `scale` null.\n"
            "- A shipped quantity (pieces, sheets, rolls, packs…) is never this characteristic."
        )
    else:
        target = (
            f"TARGET CHARACTERISTIC: {spec.name}\nMEANING: {spec.hint}\n"
            "- `value` is a concrete normalised string (never a regex or `$1`), in ONE consistent "
            "format for the same value across rows. null when the row says nothing about it.\n"
            "- Without groups, `value` is the same for EVERY row the pattern matches. When `value` "
            "contains numbers written in the row that differ from row to row, capture each of them "
            "in its own group `(…)` (other groups `(?:…)`), in the order they appear in `value`: "
            "every matched row then gets `value` in the same format with its own numbers."
        )
    return f"""\
You extract ONE characteristic from rows of free-text item descriptions.
Each row is one description of an item of the market below.

MARKET: {config.name}
{config.description}

{_analyst_brief(with_fields=True)}

{_other_fields_context(config, spec)}{target}

Answer with JSON {{"pattern": string, "value": string|null, "scale": number|null}}:
- `pattern`: a SHORT regex with the evidence for `value` in this row. It MUST match the row. It is \
applied to every other row, so generalise it to rows that deserve the same answer and to nothing \
else; a row that two different values match is asked again.
- A null `value` is stored for this exact row only; its pattern is ignored.

{_REGEX_RULES}"""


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
) -> str:
    parts = [f"ROW:\n{text}"]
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


# ── research: пошук припущень у вебі ─────────────────────────────────────────


SEARCH_QUERIES = 2  # скільки пошукових запитів модель може зробити на групу (тарифікується кожен)


def research_system(config: MarketConfig) -> str:
    return (
        f"MARKET: {config.name}\n{config.description}\n\n"
        "You investigate ONE product for a market analyst: several rows of customs or sales data that "
        "describe the same product or product line. Use Google Search to identify the product: "
        "manufacturer, model or line, technical specification. Make at most "
        f"{SEARCH_QUERIES} search queries: search by the product subject first, refine only if needed. "
        "Then write down what you found for each characteristic the analyst asks about: the value, the "
        "evidence with its source, and the KIND of evidence:\n"
        "- exact: a source names this very product (its model, article, trade name or standard number "
        "from the rows) and states the value;\n"
        "- line: a source states it for the manufacturer's product line or range this product belongs to;\n"
        "- indirect: inferred from similar products, a typical range, composition or other circumstantial "
        "evidence.\n"
        "A measure is one number for this product: when sources give a range or values for several "
        "variants, find which one this product is (grade, model, size) and say why. When nothing "
        "singles one out, still write down the range or values found for its line or kind, with "
        "their source: the analyst needs a working estimate.\n"
        "If nothing ties a source to this product's maker or line, say the characteristic is not "
        "established instead of picking a likely candidate. A product without a brand or maker has no "
        'value, not a placeholder like "generic". Do not invent values. Be concise.'
    )


def research_prompt(
    subject: str,
    rows: Sequence[tuple[str, dict[str, str]]],
    fields: Sequence[FieldSpec],
) -> str:
    """Група: що шукати (subject), кілька її описів із уже вирішеними значеннями й поля для пошуку."""
    parts = ["PRODUCT:", subject, "", "ROWS OF THIS PRODUCT (with values already decided from the text):"]
    for row, decided in rows:
        pairs = "; ".join(f"{name}={value}" for name, value in decided.items())
        parts.append(f'- "{row}"' + (f" → {pairs}" if pairs else ""))
    parts += ["", "CHARACTERISTICS TO FIND:", *(f"- {_research_field(spec)}" for spec in fields)]
    return "\n".join(parts)


def group_system(config: MarketConfig) -> str:
    return (
        f"MARKET: {config.name}\n{config.description}\n\n"
        "Rows below are product descriptions in which some characteristics are still missing. A web "
        "search will look them up, and each search costs money, so group the rows: one group per product "
        "or product line of one maker, so that ONE search answers the missing characteristics of every "
        "row in the group. Rows of the same line with different sizes belong together when the missing "
        "characteristics do not depend on the size.\n"
        'Answer with JSON {"groups": [{"subject": string, "rows": [id], "researchable": bool, '
        '"fields": [string]}]}:\n'
        "- `subject`: a short search query that identifies the product: maker or brand plus the line, "
        "model or grade as written in the rows. Not a sentence. To add rows to an EXISTING GROUP, repeat "
        "its subject exactly.\n"
        "- `researchable`: false when the rows give nothing a search could identify the product by (no "
        "maker, brand, model or line) — such rows are not searched.\n"
        "- `fields`: which of the rows' missing characteristics (see their meanings) a search for this "
        "subject can establish. Leave out characteristics the subject cannot determine (for example, a "
        "value that differs between items of the line and the rows do not say which item). Properties of "
        "a single item — its dimensions, its shipped quantity — are never established by a search for "
        "the line: leave them out.\n"
        "- Every row id appears in exactly one group."
    )


def group_prompt(
    rows: Sequence[tuple[int, str, dict[str, str], Sequence[str]]],
    fields: Sequence[FieldSpec],
    existing: Sequence[str] = (),
    feedback: str = "",
) -> str:
    parts = ["CHARACTERISTICS:", *(f"- {_research_field(spec)}" for spec in fields)]
    if existing:
        parts += ["", "EXISTING GROUPS:", *(f"- {subject}" for subject in existing)]
    parts += ["", "ROWS TO GROUP:"]
    for row_id, text, decided, missing in rows:
        known = "; ".join(f"{name}={value}" for name, value in decided.items())
        parts.append(f"[{row_id}] {text}\n    decided: {known or '—'} | missing: {', '.join(missing)}")
    if feedback:
        parts += ["", f"YOUR PREVIOUS ANSWER WAS NOT ACCEPTED: {feedback}"]
    return "\n".join(parts)


def derive_system(config: MarketConfig, spec: FieldSpec, source: FieldSpec) -> str:
    if spec.is_closed:
        target = f"ALLOWED VALUES: {', '.join(spec.values)}\n- `value` is one of the allowed values."
    else:
        target = "- `value` is ONE number in the unit and format shown in MEANING."
    return (
        f"MARKET: {config.name}\n{config.description}\n\n"
        f"{_analyst_brief(with_fields=True)}\n\n"
        f"You derive the characteristic {spec.name!r} from values of the characteristic "
        f"{source.name!r}.\n"
        f"SOURCE CHARACTERISTIC: {source.name} — {source.hint or 'as written'}\n"
        f"TARGET CHARACTERISTIC: {spec.name}\nMEANING: {spec.hint}\n{target}\n"
        "- null when the source value does not determine the target.\n"
        'Answer with JSON {"items": [{"id": number, "value": string|null}]}, one item per source value.'
    )


def derive_prompt(items: Sequence[tuple[int, str]], feedback: str = "") -> str:
    lines = [f"[{item_id}] {value}" for item_id, value in items]
    parts = ["SOURCE VALUES:", *lines]
    if feedback:
        parts += ["", f"YOUR PREVIOUS ANSWER WAS NOT ACCEPTED:\n{feedback}"]
    return "\n".join(parts)


def _research_field(spec: FieldSpec) -> str:
    if spec.is_closed:
        kind = f"one of: {', '.join(spec.values)}"
    elif spec.is_measure:
        kind = "a number with its unit"
    else:
        kind = "free text, short"
    meaning = f" — {spec.hint}" if spec.hint else ""
    return f"{spec.name} ({kind}){meaning}"


def research_format_system() -> str:
    return (
        "You turn a product research note into JSON. Return "
        '{"items": [{"field", "value", "basis", "confidence"}]} '
        "with one item per requested characteristic, using its exact name. `value`: for a closed list, "
        "exactly one of the allowed values; for a measure, one number with the unit shown in the "
        "characteristic's meaning; for free text, a short string in the format its meaning asks for. "
        "When the note gives a range or several values, choose the one that fits THIS product "
        "(its grade, model, size or other identifier), with the evidence for it. When nothing singles "
        "one out, choose the value most likely for THIS product from its form, use and size in the "
        "rows, set confidence low and name the range in `basis`. `value` is null when the note gives "
        "no value at all for this product, its line or kind. "
        "`basis`: one short sentence in Ukrainian saying what the value rests on and which "
        "source it comes from, or why it is null. `confidence` follows the kind of evidence the note gives "
        "for that value: exact → high, line → medium, indirect or chosen from a range → low; when the "
        "note does not say, low. "
        "null when value is null. A placeholder for a missing value (generic, unbranded, n/a) is null. "
        "Never add a value the note does not support."
    )


def research_format_prompt(
    notes: str, fields: Sequence[FieldSpec], text: str = "", feedback: str = ""
) -> str:
    lines = "\n".join(f"- {_research_field(spec)}" for spec in fields)
    parts = [f"PRODUCT:\n{text}\n"] if text else []
    parts += [f"CHARACTERISTICS:\n{lines}", f"RESEARCH NOTE:\n{notes or '(empty — no sources found)'}"]
    if feedback:
        parts.append(f"YOUR PREVIOUS ANSWER WAS NOT ACCEPTED:\n{feedback}")
    return "\n\n".join(parts)
