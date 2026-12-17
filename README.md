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

## Guided mode (`adn run`)

For analysts who do not want to compose commands. `adn run` asks for the input file (from `data/input/`),
the config (from `configs/`) and a project name, detects the source (VAT register or customs) from the
column headers, and runs `filter` → (`split`) → `parse` in order. Before the first step it checks the
LLM access (see [Setup checks](#setup-checks)), and at the end it offers `review` if the model made
proposals that were not accepted automatically.

- Dialogs are keyboard-driven (↑/↓ + Enter, Т/Н or Y/N for yes/no, a key-hint line under each question).
  When there is no real terminal (pipes, CI) they fall back to plain numbered prompts, so the whole
  flow can still be scripted through stdin.
- The input file is never modified: the table is written to `data/output/<project>/<project>_result.xlsx`.
- Steps that end with rows left undecided (call budget, failures) offer to run again; the run stops
  when a repeat makes no progress.
- Re-running with the same project name continues from the saved decisions; "start from scratch"
  resets them after confirmation.
- Only the first sheet of a workbook is processed (the name is shown).

The direct commands below stay available for scripting and fine control.

## Setup checks

| Command | What it does |
|---|---|
| `adn init [folder]` | Creates `configs/` (with examples), `data/input`, `data/output`, `docs/` and `.env`. Never overwrites existing files. |
| `adn setup` | Asks for the provider (Vertex AI project or Gemini API key), writes `.env`, verifies access. |
| `adn doctor [--offline]` | Reports folders, `.env` values, Google Cloud sign-in and a minimal live request (tens of tokens). |
| `adn check-config <file>` | Validates a market config and shows how ADN reads it (use it on AI-drafted configs). |

`adn run` repairs what it can on the way: it fills in a missing `.env` value, offers to run
`gcloud auth application-default login` (or tells where to install gcloud, or to switch to a Gemini key),
and turns typical API failures (invalid key, no access, quota, network) into a plain instruction.
Files held open by Excel produce a "close the file" message instead of a system error.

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

  A row waiting in the queue is not sent to the model again: the next parse would get the same answer.
  The stats table shows it as `N на review`, not as undecided, so it is no reason to rerun parse.
  A rule learned later still decides it; `--fresh` asks it again.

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

Analysts download a zip from the repo's Releases page and need neither Python nor `pip`.
A GitHub Actions workflow (`.github/workflows/build.yml`) builds it for **macOS Apple Silicon**
(`adn-<version>-macos-arm64.zip`) and **Windows x64** (`adn-<version>-windows-x64.zip`).

Each zip holds one ready workspace, `ADN/`:

```
adn / adn.exe        the program (PyInstaller one-file binary)
start.command        macOS launcher  |  start.bat  Windows launcher
.env                 LLM access, filled in by the first launch
configs/examples/    2 examples for each source (pdv/, customs/) + generic-annotated
data/input/          source xlsx
data/output/         results and the saved decisions per project
docs/                cheatsheet.md (analyst flow), config-guide.md (config format + AI prompt)
```

**Analyst's flow:** unzip to a permanent folder → double-click `start.command` / `start.bat` → answer the
questions of `adn run`. The launcher changes into its own folder, removes the "downloaded from the Internet"
mark (Gatekeeper / SmartScreen), puts `adn` on `PATH` for that window, runs `adn run`, and leaves the
terminal open. The first launch walks through the LLM access setup. A one-page guide for analysts:
[`docs/cheatsheet.md`](src/adn/templates/docs/cheatsheet.md); config format and the prompt for an AI
assistant: [`docs/config-guide.md`](src/adn/templates/docs/config-guide.md).

**Updating:** replace only `adn` / `adn.exe`; `.env`, `configs/` and `data/` hold the user's settings and
saved decisions.

**Publishing a build** (maintainer): bump `version` in `pyproject.toml` and `src/adn/__init__.py` in a PR
to `main`, merge it, then tag the merge commit:

```bash
git checkout main && git pull
git tag v0.5.0 && git push origin v0.5.0
```

The tag runs the tests (macOS + Windows), builds both zips and attaches them to a Release
(text from `.github/release-notes.md`). To test without releasing, run the workflow manually
(Actions → build → Run workflow) and download the artifacts. Local build for the current platform:
`./scripts/build.sh`, then
`uv run --no-project python scripts/package.py --binary dist/adn --launcher packaging/start.command --name adn-local`.

Builds are unsigned. Windows Defender can flag unsigned PyInstaller binaries; signing (or shipping a
one-folder build) is the fix if that happens.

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
