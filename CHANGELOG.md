# Changelog

Формат: [Keep a Changelog](https://keepachangelog.com/uk/1.1.0/).
Версії: [SemVer](https://semver.org/) на осі 0.y.z, політика в [docs/tz/00-versii.md](docs/tz/00-versii.md).
Протоколи приймання: [docs/releases/](docs/releases/).

## [Unreleased]

### Added

- `adn` без підкоманди — сесія: профіль обирається раз, перемикається в меню, помилка команди повертає в меню. Пункти: run, run --full, apply, profile, project check, open, learn, новий профіль, doctor.
- Команда з профілем без `--project` у терміналі пропонує список профілів з назвами; з `--yes` друкує наявні.
- `apply` пропонує спершу xlsx цього профілю; `profile` і `learn` без `--input` дають вибрати файл з `data/input/`.
- Чернетка аліаса — префікс до першої цифри; `apply` показує покриття в черзі і причину пропуску.
- `review_queue` згортається до унікальних формулювань (`key_exact`, timsort за частотою).
- `LATEST.txt` у теці прогону; `hint_columns` у `source.yaml` (підказка Type/ТМ у черзі).
- `project check` друкує аркуш і два приклади опису.
- Після прогону: аркуш `preview`, файл `*__preview.xlsx` і топ лінійок/невпізнаних у терміналі.
- Під час `adn run` у терміналі — прогрес фаз (читання, словник, запис), якщо це TTY.
- Робочий xlsx прогону: аркуш `як_працювати`, без `normalized` (здача — `adn run --full`).
- Чернетка аліаса після артикула: `AnimAll 0466 миска металева 420` → `миска металева`.
- Чернетка `_suggest_alias` у робочій `review_queue` (не пишеться в словник сама).
- `suggest_alias` у `normalizer/alias_draft.py` — спільна для apply і черги.
- У `run_summary` рядок «Простими словами» і «Де всі рядки з лінійкою».
- `як_працювати` розрізняє робочий файл і здачу `--full`.
- Префільтр `require_hint` (напр. Type = Корм для тварин) — зріз за міткою на сирому аркуші.
- Профіль `triplex-feed-ua`: корм Триплекс на зерні ТМ аналітиків.

### Changed

- Назви в CLI і xlsx без прив’язки до ринку чи місяця: «Обробити файл», «Фінальний файл» замість «здачі», «Словник і правила» / «LLM» замість «трек А / Б», «Підсумок обробки» замість «світлофора», Subbrand замість «лінійки». Ключі `run_summary`: `Закрито словником і правилами`, `Закрито LLM`, `УВАГА: LLM не відпрацював`, `Унікальних Subbrand`, `Де всі впізнані рядки`.
- `adn profile` → `adn explore`: «профіль» — це папка `projects/<id>`, а команда аналізує сирий файл. Стара назва працює, але прихована з `--help`.
- Профіль задається лише `--project`. `ADN_PROJECT` / `NORMALIZER_PROJECT` більше не підставляють дефолт.
- Результат прогону: `data/output/<проєкт>/<вхід>__run_<дата-час>.xlsx`. Старий файл не перезаписується без `--yes`.
- Один цикл аналітика: xlsx → `adn apply`. `aliases_manual` читається в прогоні без `dict build`.
- Світлофор не порівнює префільтр із «минулим місяцем» на першому прогоні.
- Холодний старт (трек А = 0): аркуш `normalized` не пишеться.

### Fixed

- Меню `adn` падало з `TypeError: … OptionInfo` на пункті doctor.
- Windows: підтвердження LLM у `learn` без `termios`; кирилиця не падає в cp1252, коли вивід іде в пайп.
- Кеш патернів запам’ятовує і промахи — fuzzy не повторюється на кожній копії тексту.
- Workflow `release`: не падає, якщо GitHub Release для тега вже існує.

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
