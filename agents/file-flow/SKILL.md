---
name: file-flow
description: >-
  Guides offline processing of a raw xlsx through adn: project profile, filters,
  description-based fields, dimensions, delivery columns, and adn run --full.
  Use when processing a raw xlsx through adn, setting up a new market profile,
  or wiring description, dimensions, or delivery columns from project yaml.
---

# File flow (adn)

Market-agnostic. Learn the market from the user task and `projects/<id>` yaml.
Do **not** hardcode market names, brands, or product lists in this skill.

## Focus: description field

Primary source of truth is the nomenclature / description column from `source.yaml`.

Attributes (dimensions, pack weight, animal/form, delivery columns, etc.) come
**from that text** via project config — never by copying analyst answer columns
(gold / highlighted cells).

Relevant keys in `projects/<id>/rules.yaml`:

- `from_description` — parse attributes out of the description
- `delivery.copy` / `delivery.pack_weight` — delivery columns and pack mass from text
- `delivery` — which columns land on the delivery sheet
- `source.yaml` `carry_columns` — original raw headers copied as-is (price, quantity, cached formula values). They do not replace columns parsed from the description.

Technical `_` columns stay off the delivery (`normalized`) sheet.

## Flow

1. **Profile** — `projects/<id>/` (`project.yaml`, `source.yaml`, `schema.yaml`,
   `filters.yaml`, `rules.yaml`, dict). New market: `adn project init`, then fill yaml.
2. **Filters** — keep / drop rows (`filters.yaml`). Spot-check `dropped` after a run.
3. **Explore / label / apply** — `adn explore` → labeling workbook → `adn apply`
   (or review_queue → `adn apply`). Rebuild / refresh dict as needed.
4. **Working run** — `adn run` (offline). Inspect terminal traffic light + sheets
   `preview` / `review_queue`. Iterate apply → run until queue is acceptable.
5. **Delivery** — `adn run --full`. Self-contained workbook: sheet `preview` inside
   the same file; no need to open a sibling `__preview.xlsx`. Open via `adn open`
   or the path in `data/output/<id>/LATEST.txt`.

## Effort log

Development measurement only. Not an analyst command and not part of `adn` daily use.

On a file-processing task, mark human actions (what a person did, not the shell command) from the first look at the file until delivery:

```bash
python tools/effort.py mark --project projects/<id> --human "Дивлюсь шапку і шукаю поле опису"
python tools/effort.py mark --project projects/<id> --human "Здача готова" --done
python tools/effort.py report --project projects/<id> --rows N --uniques N --decisions N
```

Add `--measures` when dimensions are parsed from the text. The report shows agent wall time and a rough human estimate (with the tool vs Excel). The Excel side is an assumption, error about ×2, not a timed analyst.

## How to extend

Add or adjust a rule in the project profile (`rules.yaml` / `schema.yaml` /
`filters.yaml`). Do **not** add market names or brand lists to this skill.

## Step log

Narrate each processing phase in three short lines. No row dumps, no code retelling.
One fact per line. Skip a line when that side has nothing new.

- **Аналітик** — what the file shows and what that means for the delivery sheet.
- **Технічно** — which column, rule, or command records it.
- **Запис** — where the result goes.

Example:

```
Бачимо одну текстову колонку номенклатури, окремо від колонок-відповідей.
Аналітик: масу, вид і лінійку беремо з цього тексту.
Технічно: source.yaml → description; rules.yaml → from_description і delivery.pack_weight.
Запис: профіль projects/<id>, не код рушія.
```
