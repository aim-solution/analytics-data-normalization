# Триплекс — флоу з нуля

Загальні кроки, поради і здачу дивіться в [гайді аналітика](../../docs/analyst-workflow.md). Тут — паспорт усього зоокаталогу.

Сирий файл: `data/input/Триплекс_1.xlsx`.  
Профіль: `projects/triplex-pet-ua`.

Це **сценарій B** (перший раз на ринку без еталона). Не плутати з ТІМ.

```
сирий xlsx  →  adn profile  →  один робочий xlsx  →  заповнити колонки
            →  adn apply    →  adn run            →  за потреби знову apply + run
```

Аналітик відкриває **лише xlsx**. Файли в `dict/*.csv` система пише сама.

---

## Що це за дані

ЄРПН (податкові накладні), не митниця. Один рядок = один SKU.

| | |
|---|---|
| Аркуш з даними | `20244069_ПЗ_1` (не `Лист1` — там півот) |
| Опис | `Номенклатура товарів/послуг` |
| Хвіст, який відрізаємо | `;GTIN…` / `;IDBY…` |
| Рядків | ~556 тис. |
| Еталон аналітиків | немає → `adn eval` і `adn dict build` **не** викликати |
| Схема виводу | поки що як у ТІМ (`Thickness` тощо) — для зоотоварів зайве; не заповнювати |

Приклад сирого опису: `Наполнитель АнимАлл древесный 5,3 кг (300г в подарок);GTIN:…`

---

## Підготовка (один раз на машині)

```bash
cd /шлях/до/analytics-data-normalization
source .venv/bin/activate          # інакше: zsh: command not found: adn
# або завжди так:  .venv/bin/adn …
```

Файл уже має лежати в `data/input/Триплекс_1.xlsx`.

Почати **з чистої словникової теки** (якщо хочеш справді з нуля, а не продовжити поточну розмітку):

```bash
rm -rf projects/triplex-pet-ua/dict projects/triplex-pet-ua/cache
```

Профіль yaml уже є. Новий ринок з іншого файла — `adn project init`, не копія `thermal-insulation-ua`.

---

## Крок 1. Контракт файла

```bash
adn project check --project projects/triplex-pet-ua \
  --input "data/input/Триплекс_1.xlsx"
```

Очікуй `OK`, назву аркуша `20244069_ПЗ_1` і два приклади опису. Не дивись `Лист1` — там півот. Якщо не OK — не той аркуш або не ті назви колонок у `source.yaml`.

---

## Крок 2. Розвідка + черга представників

```bash
adn profile --project projects/triplex-pet-ua \
  --input "data/input/Триплекс_1.xlsx" \
  --export-clusters "data/output/triplex-pet-ua/Триплекс_1__labeling-queue.xlsx" \
  --clusters 500
```

Якщо файл черги вже є — команда не перезапише без `--yes`. Або вкажи новий шлях.

Орієнтир по цьому масиву:

| Цифра | Значення |
|---|---|
| Після префільтра | майже всі рядки (фільтр майже порожній — так і треба на старті) |
| Стиснення | ~197× — словник має сенс |
| 500 представників | ~83% обсягу |
| До 80% | орієнтовно рядок ~445 за колонкою **Кум. частка** |

Це **не** черга прогону на 556 тис. рядків.

---

## Крок 3. Розмітка — один xlsx

Відкрий `data/output/triplex-pet-ua/Триплекс_1__labeling-queue.xlsx`.

| Колонка | Хто | Що робити |
|---|---|---|
| `#`, входження, частки, рядок-джерело, фрагмент | система | не чіпати |
| **Subbrand** | ти | канонічна лінійка. Обов’язково. Одна назва на всі фасування |
| Brand, Type, Form type | система / ти | якщо в ЄРПН уже є `ТМ` / `Type` — підказка; можна правити. Не рішення matcher |
| **Alias** | ти / чернетка | префікс до першої цифри (`НЕКСГАРД СПЕКТРА`, не «фрагмент мінус числа»). Порожня — `apply` виведе сам |
| Коментар | ти | собі, у словник не йде |

Не треба всі 500 рядків. Зупинись на **Кум. частка ≈ 80–90%**.

Приклад: `New Наповнювач АнімАлл деревний 2 кг` і `…5,3 кг лаванда` → один Subbrand `AnimAll деревний`.

Не відкривай `taxonomy_manual.csv` і не пиши аліаси руками в csv.

---

## Крок 4. Застосувати рішення

```bash
adn apply --project projects/triplex-pet-ua \
  --workbook data/output/triplex-pet-ua/Триплекс_1__labeling-queue.xlsx
```

Спочатку можна `--dry-run`: покаже лічильники, диск не змінить.

Очікуй щось на кшталт: нові суббренди + нові аліаси, шлях `projects/triplex-pet-ua/dict/`.  
Повтор тієї ж команди на вже імпортованому файлі дасть `Нових суббрендів: 0` — так і має бути.

`adn dict import-labels` — стара назва того самого. `adn dict build` тут не потрібен.

---

## Крок 5. Прогін

```bash
adn run --project projects/triplex-pet-ua \
  --input "data/input/Триплекс_1.xlsx" --yes
```

Пише новий файл (не перезаписує старий):

`data/output/triplex-pet-ua/Триплекс_1__run_<дата-час>.xlsx`

Час: ~1,5 хв. Дивись **термінал** (топ лінійок) і файл `*__preview.xlsx` (~10 КБ). Робочий прогін ~170 КБ; `normalized` на ~70 МБ — лише `adn run --full`. Шлях — `data/output/triplex-pet-ua/LATEST.txt`.

Порожній словник: `normalized` не пишеться, CLI скаже спочатку `labeling_queue`.

| Показник | Норма після першого словника | Якщо ні |
|---|---|---|
| Трек А | помітно > 0% (ціль пізніше ≥ 70%) | аліаси не підхопились або занадто вузькі |
| Частка в черзі | менше 100% | те саме |

Аркуші робочого файла: `як_працювати`, `preview`, `review_queue`, `dropped`, `run_summary`.  
`normalized` з’являється лише з `adn run --full`. Поруч завжди `*__preview.xlsx`.

---

## Крок 6. Дотиснути (цикл)

Якщо світлофор ще «увага»:

1. Відкрий **новий** файл прогону, аркуш `review_queue`.
2. Іди групами за `_flags` (`subbrand_not_resolved` першим). Не зверху вниз на півмільйона.
3. Одна дія на рядок: `_ok` **або** `_fix_subbrand` **або** `_fix_subbrand` + `_fix_alias`.
4. Знову:

```bash
adn apply --project projects/triplex-pet-ua --workbook <файл-прогону>
adn run --project projects/triplex-pet-ua --input "data/input/Триплекс_1.xlsx" --yes
```

Порожній Subbrand не підтверджуй `_ok`.

Плато: наступні ~50 рішень дають менше 1% покриття — зупинись.

---

## Крок 7. Здача

Норми світлофора: трек А ≥ 70%, черга ≤ 35%. Тоді:

```bash
adn run --project projects/triplex-pet-ua \
  --input "data/input/Триплекс_1.xlsx" --full --yes
```

Спочатку відкрий `*__preview.xlsx` (~10 КБ). Повний результат — аркуш **`normalized`** у `*__run_*.xlsx` (~70 МБ): один рядок = позиція, колонки `Subbrand` і `Product name`. Шлях — `LATEST.txt`.

На зданих рядках (є Subbrand) порожнього `Product name` бути не повинно.

---

## Чого не робити

| Дія | Чому |
|---|---|
| `adn run` на цей файл з профілем ТІМ | інший контракт колонок |
| `adn eval` / `adn dict build` | немає еталона |
| Відкривати `dict/*.csv` як робочий стіл | це сховище, не UI |
| Розмічати весь `review_queue` до словника | спочатку 500 представників |
| Писати в `normalized_2024-12.xlsx` | старий прогін ТІМ, інший ринок |

---

## Команди одним списком

```bash
source .venv/bin/activate

adn project check --project projects/triplex-pet-ua \
  --input "data/input/Триплекс_1.xlsx"

adn profile --project projects/triplex-pet-ua \
  --input "data/input/Триплекс_1.xlsx" \
  --export-clusters "data/output/triplex-pet-ua/Триплекс_1__labeling-queue.xlsx" \
  --clusters 500

# …розмітка Subbrand / Alias у цьому xlsx…

adn apply --project projects/triplex-pet-ua \
  --workbook data/output/triplex-pet-ua/Триплекс_1__labeling-queue.xlsx

adn run --project projects/triplex-pet-ua \
  --input "data/input/Триплекс_1.xlsx" --yes

adn run --project projects/triplex-pet-ua \
  --input "data/input/Триплекс_1.xlsx" --full --yes
```

Сесія аналітика на цьому файлі (2026-09-24, без інтернету): [obrobka-analitika.md](obrobka-analitika.md).

Загальні сценарії A/B/C — [docs/tz/02-jak-pracjuvaty.md](../../docs/tz/02-jak-pracjuvaty.md). CLI — [docs/tz/06-cli.md](../../docs/tz/06-cli.md).
