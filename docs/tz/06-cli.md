# 06. CLI — сучасний і зручний

## 1. Мета

Аналітик не згадує п’ять шляхів `tools/*.py` і різницю `--gold` / `--input`.  
Є **одна програма** `adn`, українські підказки, діалог там, де бракує аргументів, і генерація профілю без копіювання пілота.

Реалізація: **Typer** (MIT) + **Rich** (MIT) + **Questionary** (MIT). Точка входу `python -m adn` і консольний скрипт `adn`. Пакет і бінар мають те саме коротке ім’я — інструмент аналітика, не бренд компанії (див. [00-nejming.md](00-nejming.md)).

Старі `run.py` / `tools/*.py` у 0.2.0 лишаються тонкою обгорткою або видаляються після `adn` з тими самими можливостями (NFR-COMPAT-01).

## 2. Карта команд

```
adn                      інтерактивне меню, якщо немає підкоманди
adn doctor               оточення, профіль, секрети (без виводу токена)
adn run                  прогін місяця (офлайн)
adn apply                рішення з одного xlsx → словник (черга розмітки або review)
adn review apply         те саме (сумісність)
adn dict build           зібрати робочі csv з еталону
adn dict mine            пропозиції аліасів з еталону
adn dict import-labels   те саме, що apply на labeling_queue
adn profile              розвідка масиву
adn eval                 якість проти еталону
adn project init         діалог нового профілю
adn project check        валідність yaml + колонки файлу
adn project migrate      schema_version профілю
adn learn                окреме навчання (LLM / пізніше локальне)
adn llm check            один тестовий виклик, якщо ключ задано
```

Глобальні опції (усюди):

| Опція | Сенс |
|---|---|
| `--project` | профіль; дефолт з `ADN_PROJECT` (fallback: `NORMALIZER_PROJECT`) |
| `--yes` | без питань (CI / скрипти) |
| `--dry-run` | де є запис |
| `--json` | машинний вивід summary (S) |

Пріоритет конфігу як у 0.1.0-alpha: прапорець → оточення → `.env` → дефолт. `.env` не перекриває шел.

## 3. Щомісячна рутина (цільові виклики)

```bash
adn run --input data/input/AIM_2025-01-12_01_ТІМ.xlsx
# робочий xlsx (як_працювати, preview, черга) без normalized
# здача: adn run --full
# output: data/output/<проєкт>/<вхід>__run_<YYYY-MM-DD_HHmm>.xlsx
# після прогону: світлофор, шлях, LATEST.txt, «наступний крок: apply того ж xlsx»

adn apply --workbook data/output/thermal-insulation-ua/<файл-прогону>.xlsx --dry-run
adn apply --workbook data/output/thermal-insulation-ua/<файл-прогону>.xlsx

adn run --input data/input/AIM_2025-01-12_01_ТІМ.xlsx
```

Якщо `--output` не задано — новий файл з часом прогону + підтвердження в діалозі (крім `--yes`). Явний `--output` на існуючий файл не перезаписує без `--yes`.

Помилка «це еталон, не сирий файл» — окреме повідомлення зі списком відсутніх колонок `source.yaml` і підказкою `adn eval` / `adn dict build`.

## 4. Діалоговий режим

Правило: **бракує обов’язкового аргумента → питання, не usage-помилка** (крім `--yes`).

Приклади:

`adn run` без `--input` → вибір файлу з `data/input/` (фільтр `*.xlsx`, ігнор `~$*`).

`adn apply` без `--workbook` → вибір з `data/output/` (включно з підкаталогами проєктів, новіші спочатку).

`adn dict mine` без `--month` → запропонувати місяці, які є і в сирому (колонка `M`), і в еталоні.

`adn eval` без `--month` → те саме.

Скасування (Ctrl+C) — код 130, без часткового запису словника.

## 5. Генерація мета-проєкту (`adn project init`)

Це головний «майстер», не копія `thermal-insulation-ua`.

### Кроки діалогу

1. Ідентифікатор профілю (`[a-z0-9-]+`), перевірка що папки немає.
2. Людська назва ринку.
3. Шлях до **зразка сирого** xlsx (можна пропустити — тоді порожній `source.yaml` з коментарями).
4. Якщо файл є: показати аркуші, вибрати аркуш; показати шапку; для кожного канонічного поля запропонувати колонку (автодетект за синонімами: `CCD_SD_TXT` → description, `TV` → hs_code, …).
5. Мапінг напрямку: унікальні значення колонки → Import / Export / skip.
6. Префільтр: ввести коди через кому (можна порожньо) + 2–3 ключові слова матеріалу.
7. Створити дерево з `_template`, підставити відповіді, порожній `dict/`, `var/`.
8. Одразу запропонувати `adn project check --input <зразок>` і `adn profile`.

Жоден крок не викликає мережу. Шаблон — файли в репозиторії, не Jinja з інтернету (якщо шаблони потрібні — прості підстановки в стандартній бібліотеці, щоб не тягнути BSD-Jinja без винятку).

### Мета-дані проєкту

`project.yaml`:

```yaml
id: dry-mixes-ua
title: Сухі суміші Україна
schema_version: 2
created_at: 2026-09-23
created_by: adn project init
```

Потрібні для `doctor`, міграцій і майбутнього desktop (X-UI-01).

## 6. Вивід у терміналі

Rich:

- таблиця світлофора (показник / значення / норма / статус);
- прогрес фаз під час прогону (Rich), якщо stderr — TTY і не `--json`; після завершення рядок зникає, лишається світлофор;
- після команди — **один** наступний крок, не стіна опцій.

Приклад після `adn run`:

```
Далі: відкрий review_queue
      або  adn review apply --reviewed data/output/<проєкт>/<файл-прогону>.xlsx --dry-run
```

## 7. Відповідність командам 0.1.0-alpha

| 0.1.0-alpha | 0.2.0 |
|---|---|
| `run.py` | `adn run` |
| `run.py --check-llm` | `adn llm check` |
| `tools/profile_input.py` | `adn profile` |
| `tools/build_taxonomy.py` | `adn dict build` |
| `tools/mine_aliases.py` | `adn dict mine` |
| `tools/ingest_review.py` | `adn review apply` |
| `tools/evaluate.py` | `adn eval` |
| `cp -r projects/thermal-…` | `adn project init` |
| (немає) | `adn dict import-labels` |
| (немає) | `adn doctor` / `adn project check` |
| `run.py --llm vertex` | `adn learn` (не всередині `run`) |

## 8. Довідка і локалізація

Тексти help — українською. Імена команд — англійські дієслова (стабільні для скриптів). У intro `adn --help` — три сценарії A/B/C з посиланням на `docs/tz/02-jak-pracjuvaty.md`.
