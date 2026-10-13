---
name: file-flow
description: >-
  Guides offline processing of a raw xlsx through adn parse: one market yaml,
  description-only fields, clusters, optional LLM on representatives.
  Use when processing a raw xlsx, setting up a new market, or changing
  description / dimension / brand fields.
---

# File flow (adn)

Market-agnostic. Learn the market from the user task and `markets/<id>.yaml`.
Do **not** hardcode market names, brands, or product lists in this skill.

## Focus: description field

Primary source of truth is the nomenclature / description column from
`input.description`. Raw extracts have stable headers, so `adn init` defaults
that column from a source template: VAT (`Номенклатура товарів/послуг`) or
customs (`CCD_SD_TXT`). Templates are not full markets — `fields` / `include`
stay per product yaml.

Attributes come **from that text** via `fields` in the market yaml — never by
copying analyst answer columns (gold / highlighted cells).

`input.keep` copies operational headers as-is (date, quantity, price). They do
not replace columns parsed from the description.

## Flow

1. **Market yaml** — `markets/<id>.yaml` (`input`, `market`, `split`, `fields`).
   New market: run `adn parse <file.xlsx> --market markets/<id>.yaml` without
   the file; fill the draft.
2. **Scope** — `market.hs_codes` (prefixes) + `include` / `exclude` on the
   description. Spot-check `out_of_market` after a run.
3. **Parse** — `adn parse <file.xlsx> --market markets/<id>.yaml`.
   Add `--no-llm` for a rules-only pass. `--sample 50` for a demo.
4. **Review unique** — one row per cluster, largest first. Edit fields there.
5. **Re-run with fixes** — `adn parse … --fixes <previous.xlsx>`.

Output: `data/output/<id>/<file>__parse_<timestamp>.xlsx`
(`result`, `unique`, `out_of_market`).

## How to extend

Add or adjust a field in `markets/<id>.yaml`. Do **not** add market names or
brand lists to this skill.

## Step log

Narrate each processing phase in three short lines. No row dumps, no code retelling.
One fact per line. Skip a line when that side has nothing new.

- **Аналітик** — what the file shows and what that means for the result sheet.
- **Технічно** — which column, field, or flag records it.
- **Запис** — where the result goes.

Example:

```
Бачимо одну текстову колонку номенклатури, окремо від колонок-відповідей.
Аналітик: масу, вид і бренд беремо з цього тексту.
Технічно: input.description; fields → Appointment, ТМ, weight_kg.
Запис: markets/<id>.yaml, не код рушія.
```
