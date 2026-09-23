# Changelog

Формат: [Keep a Changelog](https://keepachangelog.com/uk/1.1.0/).
Версії: [SemVer](https://semver.org/) на осі 0.y.z, політика в [docs/tz/00-versii.md](docs/tz/00-versii.md).
Протоколи приймання: [docs/releases/](docs/releases/).

## [Unreleased]

(наступні патчі 0.2.x і Should з ТЗ, які не ввійшли в 0.2.0a1)

## [0.2.0a1] — 2026-09-23

Пререліз альфи за ТЗ ADN-TZ-1.2. Тег `v0.2.0a1`. Протокол: [docs/releases/0.2.0a1.md](docs/releases/0.2.0a1.md).

### Added

- Пакет і CLI `adn` (Typer + Rich + Questionary): `run`, `learn`, `eval`, `profile`, `doctor`, `review apply`, `dict build|mine|import-labels`, `project init|check|migrate`, `llm check`.
- Інтерактивне меню, якщо викликати `adn` без підкоманди.
- Шаблон `projects/_template/` і діалог нового профілю.
- `parse.yaml` (у т.ч. `mode: single` для накладних).
- `taxonomy_manual.csv`, `product_index_manual.csv`, імпорт `labeling_queue`.
- Журнал `var/review_events.jsonl`, колонка `_note` у черзі.
- Чесний `adn eval`: декларації / суббренд+товщина / назва / поля.
- `pytest` на фрагментах пілота, перевірках кандидата LLM, CLI, eval, review.
- Профіль-розвідка `projects/triplex-pet-ua` (ЄРПН, порожній словник).

### Changed

- `adn run` завжди офлайн і не пише `aliases_llm.csv`; навчання — `adn learn`.
- Змінні оточення `ADN_PROJECT` / `ADN_USE_CACHE` (старі `NORMALIZER_*` ще читаються).
- Fuzzy-зіставлення через RapidFuzz (fallback — difflib).
- `build_taxonomy` підхоплює `taxonomy_manual` без обов’язкової перегенерації сенсу історії.

### Fixed

- Помилка контракту «еталон замість сирого» — окреме повідомлення, не traceback.
- `ingest` ігнорує незаповнені `CHANGE_ME` у `source.yaml`.

### Removed

- Немає: старі `run.py` / `tools/*` лишаються тонкою сумісністю.

## [0.1.0-alpha] — 2026-09

Закрита альфа в коміті `28bd40c` (до гілки `feat/0.2.0-adn`).

- Рушій `normalizer/` + профіль `thermal-insulation-ua`.
- Вхід: `run.py`, окремі `tools/*.py`.
- Пілот ТІМ, грудень 2024.

[Unreleased]: https://github.com/aim-solution/analytics-data-normalization/compare/v0.2.0a1...HEAD
[0.2.0a1]: https://github.com/aim-solution/analytics-data-normalization/releases/tag/v0.2.0a1
[0.1.0-alpha]: https://github.com/aim-solution/analytics-data-normalization/tree/28bd40c
