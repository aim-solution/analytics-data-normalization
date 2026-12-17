# Handoff: перевірка «живих» формул Catalog на Windows (Excel)

Гілка: `feat/catalog-live-formulas` (поверх `feat/catalog-research`, версія 0.6.0).
Виконавець: агент або людина на Windows із **ліцензованим Excel** (на macOS у нас Excel лише для читання).
Завдання: **перевірити й звітувати, код не змінювати**. Знайдене — у звіт (формат у кінці).

## 1. Проблема і що змінено

ADN після дослідження (research) пише книгу результату з двох аркушів:

- `data` — рядки файлу; клітинки, заповнені дослідженням, **жовті**;
- `Catalog` — довідник: рядок на групу товарів (той самий товар з різними артикулами), колонка на
  характеристику. Аналітик править значення групи тут — одна правка на всі рядки групи.

**Було (гілка `feat/catalog-research`, варіант A):** у жовтих клітинках `data` — готові значення.
Правка в Catalog з'являлась у `data` лише після «зберегти → закрити → `adn run`».

**Стало (ця гілка, варіант C):** жовта клітинка `data` — формула, що бере значення групи з Catalog
за прихованим ключем групи (`adn_group`):

```
=IFERROR(IF(INDEX(Catalog!$E$2:$E$4,MATCH($H2,Catalog!$I$2:$I$4,0))="","",INDEX(…)),"")
```

Бібліотека XlsxWriter записує формулу **разом із уже порахованим значенням**, тож програми без Excel
(polars/pandas, Power Query, сам ADN) бачать значення. XlsxWriter також ставить прапорець «перерахувати
всі формули при відкритті» — Excel перераховує книгу щоразу, коли її відкриває.

**Вже перевірено на macOS (без Excel):** формули й записані значення збігаються (тест
`conftest.lookup_mismatches` в усіх наскрізних тестах); значення читаються polars і openpyxl;
правка в Catalog (через openpyxl) після `parse` застосовується до всіх рядків групи; 50 000 рядків
(64 285 формул) пишуться за ~3,5 с; зібраний бінарник працює.

**Не перевірено — це і є ваше завдання:** як поводиться **справжній Excel**:
правка → перерахунок → збереження → читання без Excel; час відкриття великої книги; захист аркуша,
випадний список, коментарі, посилання; блокування файлу при запуску ADN.

## 2. Підготовка

PowerShell, у корені репозиторію:

```powershell
git fetch origin
git switch feat/catalog-live-formulas
git pull
uv sync --extra dev     # нова залежність xlsxwriter + pytest/ruff (extra dev)
uv run pytest -q        # очікується: 298 passed
$repo = (Get-Location).Path
```

Якщо кирилиця в консолі «ламається»: `$env:PYTHONIOENCODING = "utf-8"` і `chcp 65001`.
PowerShell 5.1 читає `.ps1` без BOM як ANSI: скрипти з кирилицею зберігайте в UTF-8 з BOM.

## 3. Тестова папка (згенерувати перед тестуванням)

Справжні дані не потрібні. Збережіть скрипт нижче **поза репозиторієм**, наприклад
`$env:TEMP\make_catalog_fixture.py`, і згенеруйте маленьку папку:

```powershell
$t = "$env:TEMP\adn-catalog-test"
Remove-Item -Recurse -Force $t -ErrorAction SilentlyContinue
uv run --project $repo python "$env:TEMP\make_catalog_fixture.py" $t
```

Скрипт створює робочу папку ADN, де всі рішення вже «збережені», тож **ні модель, ні пошук не
потрібні**:

- `configs/catalog-test.yaml` — 3 характеристики: `бренд` (текст), `тип` (перелік SW/GW),
  `густина` (вимір, кг/м³);
- `data/input/catalog-test.xlsx` — 7 рядків ПДВ (5 описів, два повторюються);
- `data/output/catalog-test/` — `include_patterns.yml` (усі рядки в ринку), `rows.yml` (що відомо з
  тексту), `research.yml` (3 групи з «знайденими» значеннями).

Другий аргумент — кількість рядків (описи повторюються), для перевірки швидкості:
`… make_catalog_fixture.py "$env:TEMP\adn-catalog-big" 50000`.

```python
"""Тестова папка для перевірки Catalog без моделі й пошуку: усі рішення вже «збережені».

Запуск:  uv run --project <репозиторій> python make_catalog_fixture.py <папка> [кількість рядків]
Без кількості — 7 рядків; з нею (напр. 50000) описи повторюються до цієї кількості: перевірка швидкості.
"""

from __future__ import annotations

import sys
from pathlib import Path

import polars as pl
import yaml

from adn.research import group_id
from adn.rules import EMPTY_VALUE, PatternList, RowMarks, row_key
from adn.tables import write_table

COLUMN = "Номенклатура товарів/послуг"  # колонка опису ПДВ — за нею adn run визначає тип даних
PROJECT = "catalog-test"

CONFIG = {
    "name": "Тест Catalog",
    "description": "Утеплювачі: мінеральна вата (SW — кам'яна, GW — скляна).",
    "fields": {
        "бренд": "торгова марка",
        "тип": ["SW", "GW"],
        "густина": {"type": "measure", "hint": "густина в кг/м³, наприклад «35 кг/м³»"},
    },
}

# опис → що ADN «знає» з тексту (None — у тексті значення немає)
ROWS = {
    "Плита Izovat Fasad 10 SW": {"бренд": "IZOVAT", "тип": "SW", "густина": None},
    "Плита Izovat Fasad 10 SW товщ. 100": {"бренд": "IZOVAT", "тип": "SW", "густина": None},
    "Плита ROCKWOOL Frontrock Max E 1000x600x100": {"бренд": "ROCKWOOL", "тип": None, "густина": None},
    "ROCKWOOL Frontrock Max E плита 50мм": {"бренд": "ROCKWOOL", "тип": None, "густина": None},
    "Вата скло GW без марки": {"бренд": None, "тип": "GW", "густина": None},
}
# Повтори рядків: один опис кілька разів у файлі (як у реальних реєстрах).
FILE_ROWS = [*ROWS, "Плита Izovat Fasad 10 SW", "Плита ROCKWOOL Frontrock Max E 1000x600x100"]

# «Знайдене пошуком» — групи research.yml (без жодного виклику моделі)
GROUPS = [
    {
        "subject": "IZOVAT Fasad 10",
        "rows": ["Плита Izovat Fasad 10 SW", "Плита Izovat Fasad 10 SW товщ. 100"],
        "values": {"густина": ("110 кг/м³", "medium", "https://izovat.example/fasad")},
    },
    {
        "subject": "ROCKWOOL Frontrock Max E",
        "rows": ["Плита ROCKWOOL Frontrock Max E 1000x600x100", "ROCKWOOL Frontrock Max E плита 50мм"],
        "values": {
            "густина": ("90 кг/м³", "high", "https://rockwool.example/frontrock-max-e"),
            "тип": ("SW", "high", "https://rockwool.example/frontrock-max-e"),
        },
    },
    {"subject": "скловата без марки", "rows": ["Вата скло GW без марки"], "values": {}},
]


def main(root: Path, rows: int) -> None:
    (root / "configs").mkdir(parents=True, exist_ok=True)
    (root / "data" / "input").mkdir(parents=True, exist_ok=True)
    out = root / "data" / "output" / PROJECT
    out.mkdir(parents=True, exist_ok=True)

    (root / "configs" / "catalog-test.yaml").write_text(
        yaml.safe_dump(CONFIG, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    texts = [FILE_ROWS[i % len(FILE_ROWS)] for i in range(rows)]
    write_table(
        pl.DataFrame({"id": list(range(1, rows + 1)), COLUMN: texts}),
        root / "data" / "input" / f"{PROJECT}.xlsx",
    )

    include = PatternList(out / "include_patterns.yml")  # усі рядки — в ринку, filter без моделі
    include.add(r"Плита|ROCKWOOL|Вата")
    include.save()
    PatternList(out / "exclude_patterns.yml").save()

    marks = RowMarks(out / "rows.yml")  # рішення для кожного рядка: значення або «немає»
    for text, values in ROWS.items():
        for field, value in values.items():
            marks.add_field(field, text, value or EMPTY_VALUE)
    marks.save()

    groups = {}
    for group in GROUPS:
        fields = list(group["values"])
        groups[group_id(group["subject"])] = {
            "subject": group["subject"],
            "researchable": bool(fields),
            "fields": fields,
            "members": {row_key(text): text for text in group["rows"]},
            "values": {
                field: {
                    "value": value,
                    "confidence": confidence,
                    "basis": "тестове значення (не з інтернету)",
                    "origin": "model",
                    "sources": [{"title": url.split("/")[2], "url": url}],
                }
                for field, (value, confidence, url) in group["values"].items()
            },
        }
    (out / "research.yml").write_text(
        yaml.safe_dump({"groups": groups}, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    print(f"Готово: {root.resolve()}")


if __name__ == "__main__":
    folder = Path(sys.argv[1] if len(sys.argv) > 1 else "catalog-test")
    main(folder, int(sys.argv[2]) if len(sys.argv) > 2 else len(FILE_ROWS))
```

### Очікуваний результат на 7 рядках

Аркуш `Catalog` (видимі колонки; `adn_group`, `adn_open`, `adn:*` приховані):

| рядок | A `товар` | B `рядків` | C `бренд` | D `тип` | E `густина (кг/м³)` | F `впевненість` |
|---|---|---|---|---|---|---|
| 2 | IZOVAT Fasad 10 | 3 | IZOVAT (сіра) | SW (сіра) | **110 (жовта)** | medium |
| 3 | ROCKWOOL Frontrock Max E | 3 | ROCKWOOL (сіра) | **SW (жовта, список SW/GW)** | **90 (жовта)** | high |
| 4 | скловата без марки | 1 | порожня (біла) | GW (сіра) | порожня (біла) | |

Аркуш `data`: колонки `id`, `Номенклатура товарів/послуг`, `include`, `бренд`, `тип`,
`густина (кг/м³)` (колонка F), приховані `adn_key`, `adn_group`. Жовті формули — 9 клітинок:
густина для рядків IZOVAT (110) і ROCKWOOL (90), тип для рядків ROCKWOOL (SW).

## 4. Сценарій A: окремі команди (без доступу до LLM)

Окремим командам потрібен `.env` з налаштуваннями LLM, але з `--max-calls 0` модель не викликається.
Підійде фіктивний ключ:

```powershell
cd $t
Set-Content .env "LLM_PROVIDER=gemini`nGEMINI_API_KEY=test-not-used" -Encoding ascii
$cfg = "configs\catalog-test.yaml"
$res = "data\output\catalog-test\catalog-test_result.xlsx"
uv run --project $repo adn pdv filter catalog-test -c $cfg -f data\input\catalog-test.xlsx -o $res --max-calls 0
uv run --project $repo adn pdv parse  catalog-test -c $cfg -f $res --max-calls 0
```

Очікується в `parse`: `LLM: викликів не було`, `Research: груп 3 …`,
`9 клітинок — припущення research …`.

### A1. Excel: відкриття, правка, перерахунок

Відкрийте `$res` в Excel.

1. Без жодних дій: `data!F2` = 110, `data!F4` = 90, `data!E4` = SW. Без помилок `#N/A`/`#VALUE!`,
   без попередження «захищений перегляд», яке блокує формули (якщо з'явилось — «Дозволити
   редагування» і записати це у звіт).
2. `Catalog!E2` → **95**. Одразу (без збереження) всі жовті клітинки густини IZOVAT у `data`
   (рядки 2, 3, 7) = 95.
3. `Catalog!D3` → оберіть **GW** зі списку. Клітинки `тип` рядків ROCKWOOL у `data` = GW.
4. `Catalog!E4` (біла, скловата) → **20**. Важливо: клітинка `data!F6` **не** формула (дослідження
   її не заповнювало), тож вона лишиться порожньою до наступного `parse` — це очікувано.
5. Спробуйте змінити сіру клітинку (`Catalog!C2`) — Excel має відмовити (аркуш захищено без пароля).
6. Наведіть на `Catalog!E2` — коментар з упевненістю й обґрунтуванням; `G` — посилання на джерело.
7. Збережіть (**Ctrl+S**) і **закрийте** Excel.

### A2. Значення після збереження бачать програми без Excel

```powershell
uv run --project $repo python -c "from adn.tables import read_table; from pathlib import Path; print(read_table(Path(r'$t\$res')).select('тип','густина (кг/м³)').rows())"
```

Очікується: `[('SW', 95), ('SW', 95), ('GW', 90), ('GW', 90), ('GW', None), ('SW', 95), ('GW', 90)]`
(рядок 5 — `None`, див. A1.4).

### A3. ADN забирає правки

```powershell
uv run --project $repo adn pdv parse catalog-test -c $cfg -f $res --max-calls 0
```

Очікується: `Правок аналітика з аркуша Catalog: 3 (збережено в research.yml).` Після цього в `data`
скловата має густину 20 (жовта формула), а `Catalog!E2`, `D3`, `E4` — **зелені** (правка аналітика).
Повторіть A2: `[('SW', 95), ('SW', 95), ('GW', 90), ('GW', 90), ('GW', 20), ('SW', 95), ('GW', 90)]`.
`data\output\catalog-test\research.yml` містить три записи `origin: analyst`.

### A4. Граничні випадки (кожен — окремий пункт у звіті)

| # | Дія | Очікується |
|---|---|---|
| a | Відсортувати Catalog за `товар` (Я→А), не зберігаючи | значення в `data` не змінились (формула шукає за ключем, не за рядком) |
| b | Очистити `Catalog!E3` (Delete) | густина ROCKWOOL у `data` — **порожня**, не `0` |
| c | Після b зберегти, закрити, прочитати як у A2 | для ROCKWOOL `None`, колонка лишається числовою (не текст) |
| d | Вписати `90-100` у `Catalog!E3`, зберегти, закрити, `parse --max-calls 0` | повідомлення `Правки з аркуша Catalog не прийнято (1)…`; значення не застосовано |
| e | Залишити файл **відкритим** в Excel і запустити `parse` | зрозуміла помилка «файл відкрито в іншій програмі…», без traceback, файл не пошкоджено |
| f | Відкрити й закрити файл без змін | чи питає Excel «Зберегти зміни?» (на Windows не питає — перевірено 2026-12-17) |
| g | (за можливості) Power Query: «Дані → З книги» на збереженому файлі | бачить значення, а не формули й не порожнечу |

## 5. Сценарій B: `adn run` (як працює аналітик)

`adn run` на старті перевіряє доступ до LLM (один короткий запит), тож потрібен **справжній** `.env`
(скопіюйте робочий `.env` аналітика в тестову папку; **не комітьте його**). Інших викликів моделі
не буде: усі рішення в тестовій папці вже є.

```powershell
$t2 = "$env:TEMP\adn-catalog-run"
Remove-Item -Recurse -Force $t2 -ErrorAction SilentlyContinue
uv run --project $repo python "$env:TEMP\make_catalog_fixture.py" $t2
Copy-Item <шлях до робочого .env> "$t2\.env"
cd $t2
uv run --project $repo adn run
```

Відповіді на питання:

| Питання | Відповідь |
|---|---|
| Файл для обробки | `catalog-test.xlsx` |
| Конфіг ринку | `configs/catalog-test.yaml` |
| Назва проєкту | `catalog-test` (за замовчуванням) |
| Почати проєкт з нуля? | **Ні** (інакше скинуться тестові рішення) |
| Запустити? | Так |
| Дослідити незаповнені характеристики? | **Ні** (за замовчуванням; «Так» викличе модель) |

Очікується: кроки `filter`, `parse` без викликів моделі; панель «Готово» з рядком
«Аркуш Catalog: правте значення там — у даних видно одразу; наступний adn run їх запам'ятає».

Далі:

1. Відкрийте `data\output\catalog-test\catalog-test_result.xlsx`, повторіть A1.2–A1.3, збережіть і закрийте.
2. Знову `uv run --project $repo adn run` з тими самими відповідями. Очікується:
   `Попередній результат catalog-test_result.prev.xlsx` і `Правки з Catalog 2 збережено`;
   у новому результаті правки на місці (зелені в Catalog, нові значення в `data`).
3. Повторіть з файлом, **відкритим** в Excel: що саме бачить аналітик (зафіксувати текст).

## 6. Сценарій C: швидкість великої книги

```powershell
$tb = "$env:TEMP\adn-catalog-big"
Remove-Item -Recurse -Force $tb -ErrorAction SilentlyContinue
uv run --project $repo python "$env:TEMP\make_catalog_fixture.py" $tb 50000
cd $tb
Set-Content .env "LLM_PROVIDER=gemini`nGEMINI_API_KEY=test-not-used" -Encoding ascii
$cfg = "configs\catalog-test.yaml"; $res = "data\output\catalog-test\catalog-test_result.xlsx"
Measure-Command { uv run --project $repo adn pdv filter catalog-test -c $cfg -f data\input\catalog-test.xlsx -o $res --max-calls 0 }
Measure-Command { uv run --project $repo adn pdv parse catalog-test -c $cfg -f $res --max-calls 0 }
```

Зафіксувати: час обох команд; **час відкриття** книги в Excel (~64 тис. формул); час реакції `data`
на правку `Catalog!E2`; чи «підвисає» Excel при прокручуванні/фільтрі. На macOS запис займав ~3,5 с.

## 7. Необов'язково: автоматизація Excel через COM

Для повторюваної перевірки A1–A2 агент може керувати Excel з PowerShell. **Не перевірено** — якщо не
працює, виконайте кроки вручну.

```powershell
$xl = New-Object -ComObject Excel.Application
$xl.Visible = $true
$wb = $xl.Workbooks.Open("$t\$res")
$data = $wb.Worksheets.Item("data"); $cat = $wb.Worksheets.Item("Catalog")
"до: " + $data.Range("F2").Value2           # 110
$cat.Range("E2").Value2 = 95                 # клітинка незахищена — запис дозволено
$xl.Calculate()
"після: " + $data.Range("F2").Value2        # 95
$wb.Save(); $wb.Close($false); $xl.Quit()
[System.Runtime.InteropServices.Marshal]::ReleaseComObject($xl) | Out-Null
```

## 8. Відомі речі поза цією перевіркою

- Опис, що починається зі знака `=`, губиться у звичайному записі результату (`filter`, `parse` без
  Catalog) — стара помилка main, окреме виправлення. У тестовій папці таких описів немає.
- Справжній пошук Google (`--max-search`) тут не перевіряється.

## 9. Звіт

Таблиця: пункт (A1.1 … A4.g, B1–B3, C) → **OK / Не OK** → що бачили (текст повідомлень, значення,
час). Для «Не OK» — скриншот і, якщо можна, сам файл `.xlsx` після кроку. Окремо: версія Excel
(Файл → Обліковий запис → Про Excel) і Windows.

Не змінюйте код і не пушіть у цю гілку; `.env` нікуди не додавайте.
