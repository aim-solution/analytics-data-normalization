# Changelog

Формат: [Keep a Changelog](https://keepachangelog.com/uk/1.1.0/).
Версії: [SemVer](https://semver.org/) на осі 0.y.z.

## [0.3.0] — 2026-10-12

Спрощення до однієї команди і одного файла ринку. Розбір лише за полем опису.

### Added

- `adn parse <файл.xlsx> --market markets/<ринок>.yaml` — єдиний робочий вхід.
- Один yaml ринку: джерело, межа (УКТЗЕД + ключові слова), поля розбору.
- Кластери за скелетом опису (`--clusters`, як старий `--clusters` у explore): LLM бачить представників, не рядки.
- `--sample`, `--llm` (модель вимкнена, доки прапорця немає), `--fixes`.
- Вихід: аркуші `result`, `unique`, `out_of_market`.
- Кеш `markets/<id>.cache.jsonl`.
- Ринки: `pet-feed`, `steel-profile`, `thermal-insulation`.
- Два шаблони сирого входу (ПДВ / митниця): канонічні `input.description`, `hs_code`, `keep`, `split`. Поля товару лишаються в yaml ринку.
- Документи CLI: інструкція за кейсами (`docs/cli_workflow_guide.md`) і технічний опис реалізації (`docs/implementation.md`).

### Removed

- 17 команд CLI (`run`, `learn`, `explore`, `apply`, `review`, `dict`, `project`, `eval`, `doctor`, `open`, …).
- Тека `projects/` (7 yaml + csv словників на ринок), `normalizer/`, `tools/`, `run.py`.
- Таксономія, product_index, густина, країни, черга `_ok/_fix_subbrand/_fix_alias`.
- Документи процедури 0.2 (`OPERATIONS.md`, `docs/tz`, `docs/mvp-*`, гайд аналітика).

Історія 0.1–0.2 лишилась у git: гілки `main` і `feat/0.2.0-adn`.

## [0.2.0a1] — 2026-09-23

Пререліз альфи. Тег `v0.2.0a1`. Замінено в 0.3.0.

## [0.1.0-alpha] — 2026-09

Закрита альфа в коміті `28bd40c` (гілка `main`).
