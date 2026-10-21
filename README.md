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

`.env.example` documents the model, timeouts and the token prices used for the cost summary.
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
```

Write it the way you would brief a colleague: no brand lists, sizes or spelling variants —
the model and the saved patterns handle those. A closed value is accepted only on evidence
named in the `description` or that field's `hint`. If a closed list changes, saved values
outside it are dropped on the next `parse`.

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
2. **split** (customs only): a declaration listing several products becomes one row per in-market
   product. It adds `item_text`, `item_share`, `source_row`, `item_no`, `item_count` and `split_status`.
   Amount columns (`KOL1`, `GRN`, `USD`, …) are divided in proportion to each item's quantity
   (m³, or m² × thickness). Out-of-market items are dropped along with their share.
3. **parse**: fills one column per field. On a split file it reads `item_text`, so each product is
   parsed on its own.

By default the file is updated in place (data only, no formatting). Use `-o out.xlsx` to write
elsewhere; this is required when the workbook has more than one sheet.

### Useful options

| Option | Effect |
|---|---|
| `--max-calls N` | LLM call budget (default 500; per field for `parse`). `0` re-applies saved patterns only, without credentials. |
| `--fresh` | Discard the project's saved patterns and start over. |
| `--only FIELD` | `parse` just this field (repeatable). |

Interrupting with Ctrl+C is safe: everything learned so far is saved, and the next run continues from there.

## What gets saved

Everything the model has decided lives in `data/output/<project>/`. This is the project's memory:
it is human-readable, and you can edit it.

| File | Contents |
|---|---|
| `include_patterns.yml`, `exclude_patterns.yml` | filter regexes |
| `patterns.yml` | field → value → regexes |
| `rows.yml` | decisions for single long rows, stored as row hashes |
| `splits.yml` | cached split of each multi-product declaration |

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
