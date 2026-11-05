# ADN — analytics data normalization

ADN turns messy free-text product descriptions in Excel exports into a clean, analysable table.
You describe a market in a short YAML file; ADN decides which rows belong to it and extracts the
characteristics you asked for (type, brand, thickness, weight, …) into their own columns.

It is **LLM-first but not LLM-per-row**. Gemini looks at one example row at a time and answers with
a decision *plus a regex* that justifies it. The regex is applied locally to every similar row at once
and saved to YAML, so a 12k-row file takes a few hundred calls, and re-running is free and
reproducible.

Two sources are supported:

| Command | Source | Description column |
|---|---|---|
| `adn pdv …` | VAT register (Реєстр ПДВ) — short lines, one product each | `Номенклатура товарів/послуг` |
| `adn customs …` | Customs declarations — long texts, often several products | `CCD_SD_TXT` |

## Setup

Requires Python 3.11+.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

Then choose an LLM provider in `.env`:

- **Vertex AI** (default): set `GOOGLE_CLOUD_PROJECT`, then run `gcloud auth application-default login`.
- **Gemini API**: set `LLM_PROVIDER=gemini` and `GEMINI_API_KEY`.

`.env.example` documents the model and timeouts. Token usage is read from the API response; set the optional `LLM_PRICE_*` variables to also see an estimated cost. Research search queries are billed apart from tokens. Their count is always shown, and `LLM_PRICE_SEARCH_1K` adds them to the cost (for Gemini 3 on Vertex, $14 per 1000 queries after a free monthly quota, which the estimate does not subtract).
Check the install with `adn --version`.

## Describe the market

```yaml
name: Теплоізоляційні матеріали
description: |
  What the market is and what is not part of it, in a few plain sentences.
fields:
  "форма": ["slab", "roll"]                    # closed list: only these values
  "тип":                                       # closed list + a short note on what each means
    values: ["SW", "GW", "XPS"]
    hint: "SW — мінеральна вата, GW — скловата"
  "Brand": "марка виробника"                   # free text: a short hint is enough
  "товщина":                                   # measure: one number with a unit
    type: measure
    hint: "товщина в мм, наприклад «100 мм»"
codes: ["6806", "7019", "3921"]                # optional: product code (УКТЗЕД) prefixes of the market
```

`codes` narrows the file before the model sees it: rows whose product code (`TV` in customs,
`Код УКТЗЕД` in pdv) starts with none of them get `include = false` without a call. Leave it out
when the market's goods are spread over codes you cannot list.

A `measure` field lands in the table as a plain number (Float64), so it can go straight into a
formula. The unit is taken from the example in `hint` and goes into the column name: `товщина (мм)`,
or just the field name when it already is the unit (`"кг"` → `кг`). Without a unit in the hint the
column keeps the field name. Patterns and saved state keep the unit (`{} мм`). When a row writes the
number in another unit (grams for a kilogram field), the model returns a multiplier and the pattern
is saved as `{}*0.001 кг`; ADN itself knows no units.

A free-text field can take its numbers from each row as well. When the model captures numbers
in groups `(…)`, every captured number becomes a `{}` slot in its value, and every matched row
gets the value in the same format with its own numbers. For example, `розміри` with
`(\d+)х(\d+)х(\d+)мм` is saved as `{}x{}x{}`. The format (separators, order) comes from the
model following the `hint`; ADN only substitutes the numbers. Without groups the value is the
same for every row the pattern matches.

Before a template (a value with `{}` slots) is saved, the model is shown what it would give the
other rows of the file that are not decided yet: values with row counts and an example fragment.
It then narrows the pattern, or confirms it by returning the same answer. This catches
a template that takes the wrong number in rows written differently (a length instead of a
thickness). A constant value is the same everywhere, so it is not shown. A constant value that
holds numbers cannot come with a pattern that matches any number (`\d`): every row would get
the numbers of this one. The model must either capture the numbers in groups or write them into
the pattern.

A field can be **derived from another field** instead of the row text, with `from`:

```yaml
  "розміри": "розміри виробу в мм, числа через «x», наприклад «1000x600x100»"
  "товщина":
    type: measure
    from: розміри
    hint: "товщина виробу в мм — найменший із розмірів, наприклад «100 мм»"
```

The model gets the unique values of the source field (`1180x580x50`, `100x1200x7500`), up to 50
per call, and returns the target value for each one. No regex is involved, so a value never
depends on where a number stands in the text. ADN checks the structure (one number in the
config's unit, or a value from the closed list), asks once more about rejected values, and saves
the answers in `derived.yml`. The source can be a text, list or measure field, but not another
derived field. `from` works on `measure` and closed-list fields.

Keep the field list short: anything an analyst can compute with a formula from other columns (area
from quantity × size, tonnes from `KOL1`, volume from tonnes / density) does not need a field. Every
field is one more pass over the file.

Write it the way you would brief a colleague: no brand lists, sizes or spelling variants —
the model and the saved patterns handle those. The config is a reference, not a rulebook: the
model follows it wherever it speaks, and where it is silent it decides from its own knowledge of
the market (with thinking on, see `.env.example`). Each field — its name, `hint` and allowed
values — is part of that brief.

A closed value still needs a cue of the item itself in the row (a word, an abbreviation, a
product kind). A bare number or quantity is never such a cue, and neither is a fragment that
another field's saved pattern already captures (a brand, a product line). Cues named in the
`description` or `hint` are always accepted. If a closed list changes, saved values outside it
are dropped on the next `parse`.

The more specific the `description`, the better the results. Working examples live in [`examples/`](examples/).

## Flow

```bash
CFG=examples/thermal-insulation.config.yaml
FILE=data/input/declarations.xlsx

adn customs filter my-project -c $CFG -f $FILE   # 1. mark rows in scope   → column `include`
adn customs split  my-project -c $CFG -f $FILE   # 2. customs only: one row per product
adn customs parse  my-project -c $CFG -f $FILE   # 3. extract fields        → one column per field
```

1. **filter**: adds `include` (true/false). Later steps only work on `include = true` rows.
   Exclude patterns win over include patterns, so a general include plus a narrower exclude
   expresses "A but not B". When a new pattern also touches other rows in a risky way — an include
   that matches rows already excluded, or an exclude that also drops undecided rows — the model sees
   them (a fragment around the match and the list of words the pattern catches) and either confirms
   or narrows it. A confirmed exclude never flips rows already included: they go back to the queue,
   the model judges each on its own, and that per-row decision (`rows.yml`) beats every pattern.
2. **split** (customs only): a declaration listing several products becomes one row per in-market
   product. Every row that states a quantity goes to the model, single-product rows too, so their
   quantity is captured as well. It adds `item_text`, `item_share`, `item_quantity`, `item_unit` (the item's own quantity and normalized unit from the text; empty when unknown), `source_row`, `item_no`, `item_count` and `split_status`.
   Amount columns (`KOL1`, `GRN`, `USD`, …) are divided in proportion to each item's quantity in the
   unit all items of the row share (the model picks it; say in the `description` which unit matters
   for the market). Without a shared unit, equally. Out-of-market items are dropped along with their share.
3. **parse**: fills one column per field. On a split file it reads `item_text`, so each product is
   parsed on its own. Fields run in parallel (up to 4 at a time), each with its own call budget.
   What stays empty afterwards goes to **research** (below), in the same run.

### Research and the Catalog sheet

After the fields are parsed, ADN collects the cells that are still empty and looks them up on
the web (Google Search grounding), once per **group** of descriptions rather than once per row:

1. **Skip rows with nothing to go on.** A description for which parse decided no field at all is
   left out: a search would have nothing to start from.
2. **Group the rows.** The model gets the remaining descriptions, up to 40 per call, with their
   decided values (brand, type, size…) and missing fields. It groups them so that one search
   answers a whole group (the same product, or one maker's product line), names each group with
   a search query (`subject`), and says which of the missing fields a search for that subject can
   establish (`fields`). A group with no maker, brand or model to search by is marked
   `researchable: false`. The model also sees the existing groups, so new rows join them on later
   runs.
3. **Search.** Groups are searched largest first: one grounded call (at most 2 Google queries are
   asked for) and a second call that turns the note into `value` + `basis` per field. ADN checks
   the structure (closed list, one number for a measure). A value that fails, such as a range, is
   asked once more with the reason, and the model picks the value that fits this product. The
   value goes to every row of the group that has no value from the rules. `--max-search N` caps the
   Google queries per run (default 100; checked before each wave of 4 groups, so the last wave can
   go slightly over). `0` builds the groups and the Catalog without searching.

The workbook gets a second sheet, **Catalog**: a product directory with one row per group (largest
first) and one column per field, in config order (a measure column carries its unit, as in `data`:
`густина (кг/м³)`). Cells show what is known about the group:

| Cell | Meaning |
|---|---|
| **yellow** | value found by research; editable |
| **green** | the analyst's edit; editable |
| white, empty | the rules found no value and neither did research; the comment says why (not searched, nothing to search by, search limit reached); type a value in |
| grey | decided from the rows' text; read-only, shown for context (several values: `; `) |

A research cell's comment holds its confidence (`high`: a source names this product; `medium`: its
product line or maker; `low`: similar products or a value picked from a range) and what it rests on.
`впевненість` is the lowest confidence in the row, `джерело` links the first page the search used
(all pages are in its comment), `рядків` and `приклад опису` show how many rows of the file the
group covers and one of its descriptions. A closed list gets a drop-down. Derived fields (`from`)
are not in Catalog: `parse` computes them from their source.

The technical columns `adn_group`, `adn_open` and `adn:<column>` are hidden. The sheet is protected
without a password: only the yellow, green and empty field cells can be edited, while sorting and
filtering still work.

In the `data` sheet the assumed cells are **yellow** and hold a formula that reads the value from
Catalog by the row's group (`adn_group`, a hidden column next to `adn_key`). An edit in Catalog
therefore shows up at once in every row of the group. The next `parse` reads Catalog first and
keeps the analyst's edits (`origin: analyst`). An edit is a field cell that differs from the
hidden `adn:<column>` (the value ADN wrote), so a Catalog older than `research.yml` (after a crash or
`--fresh`) is not read as edits. Patterns always win over research: once a rule decides the cell,
it is no longer an assumption.

Formula cells carry no cached value until Excel (or LibreOffice) recalculates the file; the workbook
asks for recalculation on open. ADN itself never reads them: it takes the values from `research.yml`.

### When the model's answer is not accepted

ADN delivers the full row to the model, checks only the structure of the answer (valid JSON, a value
from the closed list, a regex that compiles and matches the row, for a measure one captured number that
gives the value), and stores the decision. Deciding what the value is stays with the model.

- **The pattern also covers rows that are already decided with another value.** The model sees those
  rows once. If it keeps its answer, the value is saved for this exact row only (`rows.yml`) and the
  decided rows stay as they are.
- **Anything else after the retries.** The row stays empty for the rules and goes to research; the
  assumption, if any, lands in Catalog for the analyst to check.

By default the file is updated in place (data only, no formatting). `parse` writes two sheets, `data`
and `Catalog`, and accepts such a workbook in place. Any other multi-sheet workbook needs `-o out.xlsx`.

### Useful options

| Option | Effect |
|---|---|
| `--max-calls N` | LLM call budget (default 500; per field for `parse`). `0` re-applies saved patterns, groups and research values only, with no LLM call. |
| `--fresh` | Discard the project's saved patterns, derived values and research for those fields (all research groups when no `--only`) and start over. |
| `--only FIELD` | `parse` just this field (repeatable). |
| `--max-search N` | `parse`: at most N Google queries for research (default 100). `0`: groups and Catalog without searching. |

Interrupting with Ctrl+C is safe: everything learned so far is saved, and the next run continues from there.

## What gets saved

Everything the model has decided lives in `data/output/<project>/`. This is the project's memory:
it is human-readable, and you can edit it.

| File | Contents |
|---|---|
| `include_patterns.yml`, `exclude_patterns.yml` | filter regexes |
| `patterns.yml` | field → value → regexes |
| `rows.yml` | decisions for single long rows, stored as row hashes |
| `splits.yml` | cached split (items and quantities) of each declaration that states a quantity |
| `derived.yml` | derived fields: field → source value → value |
| `research.yml` | research groups: subject, member rows, searchable fields, and values with basis, sources, origin (`model` / `analyst`) |

The final columns depend only on these files, so the same files always give the same table.
After changing how text is normalized, ADN warns about saved exact matches that no longer
find their row. Re-run those projects with `--fresh`.

## Development

```bash
pytest          # tests use a scripted fake LLM; no credentials needed
ruff check src tests
```

Code map: `engine.py` (pick → ask → validate → apply loop), `filtering.py`, `splitting.py` and
`parsing.py` (the three steps), `rules.py` (regex checks and YAML stores), `prompts.py`, `llm.py`
(Gemini client and cost tracking), `cli.py`.

## Roadmap

- The config (`name`, `description`, `fields`: list, `values` + `hint`, `measure`, free text) is the contract for a future
  service with a form that builds it; a JSON Schema can be exported from the pydantic `MarketConfig`.
- The VAT and customs configs of one market differ only by a short paragraph about the source (see
  `examples/advertising-sheets.*.config.yaml`); a service would keep one market definition plus per-source notes.
- The form can collect the `description` step by step (what is in, what is out, the unit of volume) and the fields from a table.
