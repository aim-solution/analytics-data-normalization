# ADN зараз

Версія **0.2.0a1**, команда `adn`. Ринок — папка `projects/<id>`. `adn run` мережу не викликає.

Нижче — розбір `data/input/Триплекс_1.xlsx` з нового профілю `projects/triplex-feed-session`. Задача: з накладних одного постачальника за січень–червень 2023 лишити роздрібний корм для собак і котів і назвати бренд. Аркуш рядків `20244069_ПЗ_1`. Колонки Type, Appointment, Type of feed і ТМ у профіль не входять.

Фінал цього прогону: **66 639** з **555 875**, словник закрив усі, черга **0**. Фармина 43 556, AnimAll 18 240, ХВОСТИК 3 980, Салютіс 366, Моя собака 292, Моя кішка 205.

## Встановлення

Один раз, Python 3.11+. Повні кроки — у [README](../README.md). Далі в цьому терміналі є `adn`.

macOS:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Windows, Git Bash (`python3` тут часто ярлик Microsoft Store; активація в `.venv/Scripts`):

```bash
py -3 -m venv .venv
source .venv/Scripts/activate
pip install -e ".[dev]"
```

Windows, PowerShell:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

## Команди

Профіль у кожній команді — `--project projects/triplex-feed-session`.

| Команда | Коли | Що робить |
|---|---|---|
| `adn project init --id … --title … --input …` | новий ринок | питає аркуш і колонки, пише `projects/<id>/` |
| `adn doctor --project …` | після правок yaml | версія, Python, чи профіль читається |
| `adn project check --project … --input …` | перед прогоном | аркуш, колонка опису, два приклади з файла |
| `adn explore --project … --input …` | аналіз файла | скільки патернів після фільтра, нічого не пише |
| `adn explore … --export-clusters <xlsx> --clusters N` | перша розмітка | те саме плюс книга `labeling_queue` |
| `adn apply --workbook … --dry-run` | перед записом словника | рахує назви й аліаси, csv не чіпає |
| `adn apply --workbook …` | після Excel | дописує `dict/taxonomy_manual.csv` і `dict/aliases_manual.csv` |
| `adn run --project … --input …` | черга | робочий xlsx без аркуша здачі |
| `adn run … --full` | здача | той самий прогін плюс аркуш `normalized` |
| `adn learn --project … --input …` | залишок не читається | окремий виклик моделі, пише `aliases_llm.csv` |

`adn review apply` і `adn dict import-labels` роблять те саме, що `adn apply`. Після `apply` команда `adn dict build` не потрібна: matcher читає ручний шар одразу.

## Кейси прапорців

`--project` обирає папку на цю команду. Іншого профілю за замовчуванням немає. Без прапорця `adn doctor` перевіряє лише оточення, а `run`, `apply`, `learn` і `project check` у терміналі пропонують список профілів; з `--yes` зупиняються і друкують цей список.

`adn` без підкоманди — сесія: профіль обирається раз, далі всі пункти меню працюють з ним. «Змінити профіль» перемикає, «Вихід» закриває. Помилка команди повертає в меню.

`--yes` знімає питання термінала. На `run` це «записати в цей файл?». На `learn` відправку в модель не замінює: Enter або Space надсилає, Esc скасовує. На `project init` пропускає зіставлення колонок, тому на першому створенні його не ставлять.

`--full` додає `normalized`. Без нього книга для черги: `як_працювати`, `preview`, `review_queue`, `dropped`, `run_summary`.

`--dry-run` нічого не пише в `dict/`.

`--no-cache` не читає `cache/patterns.json`. `--output` задає шлях самим; без нього файл лягає в `data/output/<профіль>/`.

## 1. Профіль

```bash
adn project init --id triplex-feed-session --title "Триплекс — корм" --input "data/input/Триплекс_1.xlsx"
```

У діалозі: аркуш `20244069_ПЗ_1`. Номенклатура → description, код УКТЗЕД → hs_code, кількість → qty1, дата виписки → date, місяць → month, рік → year. Гривні в `value_usd` не класти. `Лист1` — зведення тонн, його не обирають.

Далі у `parse.yaml` цього джерела: `mode: single` і зріз `;GTIN` / `;IDBY` з кінця опису. Це правка файла, не команда.

```bash
adn doctor --project projects/triplex-feed-session
adn project check --project projects/triplex-feed-session --input "data/input/Триплекс_1.xlsx"
```

Check відповів `OK`, аркуш `20244069_ПЗ_1`, опис «Номенклатура товарів/послуг». Два приклади — наповнювач з початку файла: check не застосовує фільтр.

## 2. Межа

Правка `filters.yaml`, не команда. Рядок лишається, якщо код у списку, є ознака собаки або кота і немає забороненого слова.

Коди: `2309103100`, `2309101100`, `2309109000`, `2309105100`, `2309905100`. Ознака тварини: dog, cat, дог, кет, кіт, собака, цуценя, puppy, kitten і близькі написання. Заборона: маркетингов, послуг, ящик для продаж, утрим, пакет зоолог. Слова «пробник» у забороні немає.

## 3. Розвідка

```bash
adn explore --project projects/triplex-feed-session \
  --input "data/input/Триплекс_1.xlsx" \
  --export-clusters "data/output/triplex-feed-session/labeling.xlsx" \
  --clusters 40
```

555 875 рядків, після фільтра 66 639. Унікальних патернів 243. Топ 40 закриває 43% обсягу. Щоб закрити 80% окремими патернами, треба близько 106 представників. Книга: `data/output/triplex-feed-session/labeling.xlsx`, аркуш `labeling_queue`.

Без `--export-clusters` та сама статистика лишається в терміналі, файла немає.

## 4. Назви

Csv аналітик не заповнює. У Excel, згори: Subbrand, Brand, Type `Корм для тварин`, Alias — короткі літери з фрагмента. Порожній рядок `apply` пропускає. Смак, вага і слово adult аліасом не є.

На цьому файлі вистачило дев'яти аліасів на шість назв: Фарміна, Фармина і Farmina → Фармина; AnimAll і Анималл → AnimAll; ХВОСТИК; Салютіс; Моя собака; Моя кішка.

```bash
adn apply --project projects/triplex-feed-session \
  --workbook "data/output/triplex-feed-session/labeling.xlsx" --dry-run
adn apply --project projects/triplex-feed-session \
  --workbook "data/output/triplex-feed-session/labeling.xlsx"
```

Dry-run і запис сказали одне: 6 суббрендів, 9 аліасів. Запис поклав їх у `projects/triplex-feed-session/dict/`.

## 5. Здача

```bash
adn run --project projects/triplex-feed-session \
  --input "data/input/Триплекс_1.xlsx" --full --yes
```

Світлофор: 66 639 / 66 639 треком А, частка черги 0%, формулювань у черзі 0. Шість брендів, сума рядків 66 639.

Записано `data/output/triplex-feed-session/Триплекс_1__run_2026-09-29_1717.xlsx`. Прев’ю — той самий stem із суфіксом `__preview.xlsx`. Вказівник — `data/output/triplex-feed-session/LATEST.txt`.

`*__preview.xlsx` лише дивляться. Колонок `_ok` і `_fix_subbrand` там немає. Рішення, коли черга не порожня, пишуть на `review_queue` робочого файла і згодовують його в `adn apply`, не прев’ю.

| Клітинка | Що писати | Наслідок |
|---|---|---|
| `_ok` | будь-яка позначка | це формулювання більше не питають |
| `_fix_subbrand` | правильна назва | лише цей текст |
| `_fix_alias` | літери з фрагмента, разом із `_fix_subbrand` | усі такі описи |
| `_suggest_alias` | чернетка вже в клітинці | саме не пишеться в словник |

Порожня черга не замінює `dropped`. `adn learn` на цих шести назвах не викликався.

Гривні і маса в лог не входять. Зв’язок із накладною на аркуші `normalized` — `_source_file` і `_source_row`.
