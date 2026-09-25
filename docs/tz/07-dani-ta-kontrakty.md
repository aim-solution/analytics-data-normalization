# 07. Дані та контракти

## 1. Сирий файл (ingest)

Контракт задає `source.yaml` профілю. Обов’язкові канонічні поля для прогону:

| Канон | Пілот (ТІМ) | Сенс |
|---|---|---|
| `description` | `CCD_SD_TXT` | текст, з якого ріжуться позиції |
| `hs_code` | `TV` | префільтр |
| `company` / `company_code` | `UKR` / `PR` | зв’язок з еталоном (ЄДРПОУ) |
| `date` / `month` / `year` | `DATA` / `M` / `Y` | період |
| `direction` | `IM_EX` | країна виробника vs призначення |
| `partner` | `PART` | контрагент |
| `origin_country` / `partner_country` | `KS_NRV` / `KS_NR` | країни |
| `qty1` / `value_usd` | `KOL1` / `USD` | довідково, не формула здачі |

Немає колонки → помилка контракту до обробки рядків (NFR-UX-02).

Аркуш: поле `sheet` (індекс або ім’я). Для файлів на кшталт `Триплекс_1` перший аркуш — півот; без явного `sheet` ingest читає не те.

## 2. Еталон (gold)

Очікувані колонки оцінки та збірки словника (пілот):

`KD`, `Date`, `Month`, `Year`, `HS Code`, `Type`, `Subbrand`, `Product name`, `prod(sales)/ imp/exp`, `UA Company`, `Foreign partner`, `Brand`, `Brand group`, `Producer holding`, `Form type`.

Ключ з’єднання сирий↔еталон у 0.1.0-alpha: `(KD, Date, HS Code)`. 0.2.0 зберігає його для порівнянності й додає метрики на рівні позиції (FR-QA-01).

Рядки `production(sales)` в оцінці 0.1.0-alpha відкидаються — зафіксувати як опцію `--include-production`, дефолт як зараз.

## 3. Вихідний xlsx

Чотири аркуші — контракт здачі. Склад колонок — `schema.yaml`.

Службові: `_ok`, `_fix_subbrand`, `_fix_alias`, `_row_uid`, `_item_text`, `_source_description`, `_track`, `_confidence`, `_flags`.

Порядок у `review_queue` — `review_columns` (спочатку дії аналітика, потім тексти, потім реквізити). Один рядок на `key_exact` фрагмента, відсортовано за `_occurrences`; `_cum_share` — кумулятивне покриття черги.

`source.yaml` може мати `hint_columns` (канон → колонка файла): значення йдуть у чергу як підказка Brand/Type, matcher їх не вирішує. `filters.yaml` може мати `require_hint` (той самий канон → точне значення), щоб лишити зріз на кшталт Type = Корм для тварин.

Типовий прогін пише робочий файл: `як_працювати`, `preview`, `review_queue`, `dropped`, `run_summary`. Аркуш `normalized` — лише `adn run --full` (здача). Порожній словник (трек А = 0) теж не пише `normalized`.

## 4. Словники

| Файл | Хто пише | Роль |
|---|---|---|
| `taxonomy.csv` | `dict build` | робоча таксономія |
| `taxonomy_manual.csv` | людина / import-labels | **нове в 0.2.0**, перекриває |
| `aliases.csv` | `dict build` | робочі аліаси |
| `aliases_manual.csv` | review apply | найвищий шар аліасів |
| `aliases_mined.csv` | dict mine apply | |
| `aliases_llm.csv` | `adn learn` | не з `adn run` |
| `aliases_proposed.csv` | mine / learn | на затвердження |
| `patterns_manual.csv` | review, лише `_fix_subbrand` | точний текст → суббренд |
| `patterns_confirmed.csv` | `_ok` | прибрати з черги |
| `product_index.csv` | dict build | (суббренд, товщина) → назва |
| `product_index_learned.csv` | прогін, нові товщини | формат зі словника |
| `product_index_manual.csv` | людина | **нове в 0.2.0** |
| `brand_by_party.csv` | dict build | ТМ/контрагент → бренд |
| `known_non_products.csv` | learn | skeleton «не наш», + відбиток таксономії |
| `new_entities_proposed.csv` | learn | черга нових сутностей |
| `var/review_events.jsonl` | review apply | журнал (заділ ML) |

## 5. Ключі тексту

Див. також [03-bazovyi-riven.md](03-bazovyi-riven.md) §3.

- `fold` / `key_exact` — ідентичність формулювання (рішення, кеш, ручні патерни).
- `skeleton` — форма без цифр (кластери, LLM-батч, not-our-product).
- Аліас — підстрока `fold`, не весь фрагмент.

Заборонено кешувати суббренд за `skeleton`.

## 6. Кеш

`projects/<id>/cache/patterns.json`: `{ fingerprint, entries[key_exact] }`.  
Поза git. Недійсний при зміні словників / `rules.yaml` / `parse.yaml`.

## 7. Робочі каталоги

| Шлях | Зміст | Git |
|---|---|---|
| `data/input/` | сирі та еталонні xlsx користувача | ігнор вмісту |
| `data/output/<проєкт>/` | результати прогонів (один файл на запуск) | ігнор вмісту |
| `projects/*/cache/` | кеш | ігнор |
| `projects/*/var/` | журнали подій | ігнор за замовчуванням |
| `projects/*/dict/*.csv` | словник | у git, крім proposed/кешу якщо шумні |

Секрети: лише `.env` (ігнор) або `~/.config/adn/secrets` (не в репо).
