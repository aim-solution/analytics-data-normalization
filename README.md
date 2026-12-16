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
adn init            # folders, .env and example configs in the current directory
```

Then choose an LLM provider in `.env`:

- **Vertex AI** (default): set `GOOGLE_CLOUD_PROJECT`, then run `gcloud auth application-default login`.
- **Gemini API**: set `LLM_PROVIDER=gemini` and `GEMINI_API_KEY`.

The generated `.env` documents the model and timeouts (template: `src/adn/templates/env.example`). Token usage is read from the API response; set the optional `LLM_PRICE_*` variables to also see an estimated cost.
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

Keep the field list short: anything an analyst can compute with a formula from other columns (area
from quantity × size, tonnes from `KOL1`, volume from tonnes / density) does not need a field. Every
field is one more pass over the file.

Write it the way you would brief a colleague: no brand lists, sizes or spelling variants —
the model and the saved patterns handle those. The config is a reference, not a rulebook: the
model follows it wherever it speaks, and where it is silent it decides from its own knowledge of
the market (with thinking on, see the generated `.env`). Each field — its name, `hint` and allowed
values — is part of that brief.

A closed value still needs a cue of the item itself in the row (a word, an abbreviation, a
product kind). A bare number or quantity is never such a cue, and neither is a fragment that
another field's saved pattern already captures (a brand, a product line). Cues named in the
`description` or `hint` are always accepted. If a closed list changes, saved values outside it
are dropped on the next `parse`.

The more specific the `description`, the better the results. Working examples live in [`src/adn/templates/configs/`](src/adn/templates/configs/) and are copied to `configs/examples/` by `adn init`.

## Flow

```bash
CFG=configs/examples/thermal-insulation.config.yaml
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
   product. It adds `item_text`, `item_share`, `item_quantity`, `item_unit` (the item's own quantity and normalized unit from the text; empty when unknown), `source_row`, `item_no`, `item_count` and `split_status`.
   Amount columns (`KOL1`, `GRN`, `USD`, …) are divided in proportion to each item's quantity in the
   unit all items of the row share (the model picks it; say in the `description` which unit matters
   for the market). Without a shared unit, equally. Out-of-market items are dropped along with their share.
3. **parse**: fills one column per field. On a split file it reads `item_text`, so each product is
   parsed on its own. Fields run in parallel (up to 4 at a time), each with its own call budget.

### When the model's answer is not accepted

ADN delivers the full row to the model, checks only the structure of the answer (valid JSON, a value
from the closed list, a regex that compiles and matches the row, for a measure one captured number that
gives the value), and stores the decision. Deciding what the value is stays with the model.

- **The pattern also covers rows that are already decided with another value.** The model sees those
  rows once. If it keeps its answer, the value is saved for this exact row only (`rows.yml`) and the
  decided rows stay as they are.
- **Anything else after the retries.** The row stays empty. If the model proposed a value, the proposal
  goes into `pending.yml` together with the rejection reasons, and parse reports how many are waiting:

  ```bash
  adn customs review my-project                # full row with the value highlighted; a / r / s / q
  adn customs review my-project --approve-all  # accept everything
  adn customs parse my-project -c $CFG -f $FILE --max-calls 0   # apply the decisions without the LLM
  ```

  `a` saves the value for that exact row (`rows.yml`). `r` records "no value", so the row is never
  asked again. `s` leaves the proposal in the queue.

By default the file is updated in place (data only, no formatting). Use `-o out.xlsx` to write
elsewhere; this is required when the workbook has more than one sheet.

### Useful options

| Option | Effect |
|---|---|
| `--max-calls N` | LLM call budget (default 500; per field for `parse`). `0` re-applies saved patterns only, without credentials. |
| `--fresh` | Discard the project's saved patterns (including pending proposals for those fields) and start over. |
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
| `pending.yml` | model proposals waiting for `review` (full row, value, pattern, reasons) |

The final columns depend only on these files, so the same files always give the same table.
After changing how text is normalized, ADN warns about saved exact matches that no longer
find their row. Re-run those projects with `--fresh`.

## Standalone build (no Python needed)

Analysts do not need Python or `pip`. A GitHub Actions workflow (`.github/workflows/build.yml`) builds
single-file executables for **macOS Apple Silicon** and **Windows x64**.

**Publishing a build** (maintainer): push a version tag, e.g. `git tag v0.4.0 && git push origin v0.4.0`.
The binaries appear on the repo's Releases page as `adn-macos-arm64` and `adn-windows-x64.exe`.
To test without releasing, run the workflow manually (Actions → build → Run workflow) and
download the artifacts from the run.

**Running it** (analyst):

1. Make a working folder and put the binary in it. Rename it to `adn` (macOS) or `adn.exe` (Windows).
2. Create the folder structure with one command (safe to repeat, never overwrites existing files):

   ```bash
   ./adn init        # macOS      |      .\adn.exe init     # Windows
   ```

   ```
   .env                 # credentials: fill in, never share
   configs/examples/    # example market configs; copy one to configs/ and edit
   data/input/          # put source xlsx files here
   data/output/         # created results per project (patterns, decisions)
   ```

   `adn init some-folder` sets up a different folder instead of the current one.
3. Fill in `.env`:

   ```ini
   # Vertex AI (default)           # or Gemini API
   LLM_PROVIDER=vertex             LLM_PROVIDER=gemini
   GOOGLE_CLOUD_PROJECT=my-project GEMINI_API_KEY=...
   ```

   For Vertex, run `gcloud auth application-default login` once. All other settings in the file are optional.
4. Put your input xlsx in `data/input/`, copy an example config to `configs/` and edit it, then run from the working folder:

   ```bash
   # macOS
   chmod +x adn
   xattr -d com.apple.quarantine adn      # once, if macOS blocks the downloaded file
   ./adn pdv filter my-project -c configs/market.config.yaml -f data/input/data.xlsx

   # Windows (PowerShell)
   .\adn.exe pdv filter my-project -c configs/market.config.yaml -f data/input/data.xlsx
   ```

`.env` is read from the **current directory**, and results are written to `data/output/<project>/` there,
so always start `adn` from the working folder. A variable set in the shell overrides `.env`.
The builds are unsigned: Windows SmartScreen may warn ("More info → Run anyway").

Local build for the current platform: `./scripts/build.sh` → `dist/adn`.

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
  `configs/examples/advertising-sheets.*.config.yaml`); a service would keep one market definition plus per-source notes.
- The form can collect the `description` step by step (what is in, what is out, the unit of volume) and the fields from a table.
