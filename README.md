# ADN — розбір товарних описів

Одна команда. Один файл ринку. Розбір лише за колонкою опису / номенклатури.

Рядки (сотні тисяч) стискаються до унікальних текстів, ті — до кластерів (той самий опис, інші цифри). Правила знімають вагу, об’єм і розміри з кожного тексту. LLM бачить лише представників найбільших кластерів.

Версія **0.3.0**. Інструкція за кейсами — [docs/cli_workflow_guide.md](docs/cli_workflow_guide.md). Поточна реалізація — [docs/implementation.md](docs/implementation.md). Сценарій демо — [docs/handover.md](docs/handover.md).

## Встановлення

Python 3.11+. У корені репозиторію:

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows Git Bash: source .venv/Scripts/activate
pip install -e ".[dev]"
cp .env.example .env               # лише якщо потрібен Vertex / Gemini
```

## Запуск

```bash
adn parse "data/input/Триплекс_1.xlsx" --market markets/pet-feed.yaml

# Кілька сирих файлів одним викликом (parse кожного + зшивка):
adn parse part1.xlsx part2.xlsx -m markets/pet-feed.yaml -o data/output/pet/q1.xlsx
```

Опції:

| Прапорець | Навіщо |
|---|---|
| `--market` | файл ринку |
| `--clusters 300` | скільки найбільших кластерів віддати в LLM |
| `--sample 50` | розібрати лише 50 кластерів — швидка демонстрація |
| `--llm` | увімкнути модель для порожніх полів. Без прапорця мережі немає |
| `--fixes попередній.xlsx` | забрати правки аналітика з аркуша `unique` |
| `--sync-yaml` | разом із `--fixes`: дописати нові аліаси брендів у yaml ринку |
| `--output шлях.xlsx` | куди писати; інакше `data/output/<ринок>/` |

Зшити кілька виходів `parse` (коли сирий масив прийшов частинами):

```bash
adn merge data/output/part1.xlsx data/output/part2.xlsx -o data/output/final.xlsx
```

## Ініціалізація ринку (`adn init`)

Створює конфігурацію ринку (`markets/<id>.yaml`) з будь-якого Excel-файлу — як з історичного еталону з розміткою аналітика, так і з нового сирого масиву даних (податкові накладні або митні декларації).

```bash
# Автоматично розпізнає еталон або сирий файл:
adn init "data/input/Триплекс_1.xlsx" -o markets/pet-feed.yaml

# Або примусово вказати режим:
adn init "data/raw_invoices.xlsx" -o markets/new-market.yaml --raw
adn init "data/gold_dataset.xlsx" -o markets/gold-market.yaml --gold
```

### Можливості та логіка `adn init`:
1. **Автоматичний вибір аркуша**: якщо `--sheet` не вказано, calamine миттєво знаходить аркуш з найбільшою кількістю рядків даних (пропускаючи порожні або зведені листи).
2. **Два шаблони входу (не два ринки)**: назви колонок у сирому витягу фіксовані, тому `init` підставляє канон, а не вгадує опис.
   - *Податкові накладні (ПДВ / ЄРПН)*: опис `Номенклатура товарів/послуг`, код `Код УКТЗЕД`, короткий `keep`, `split: false`.
   - *Митні декларації (ВМД / імпорт / експорт)*: опис `CCD_SD_TXT` (не `NAME_PRIM`), код `TV` або `TNVED`, `keep` митниці, `split: true`.
   - `fields`, `include` і `hs_codes` лишаються в yaml конкретного ринку: корм і профіль — обидва ПДВ, але різні товари.
3. **Відокремлення технічних реквізитів (`keep`)**:
   - З шаблону входу: дата, кількість, ціна одиниці, вага/вартість (і `IM_EX` / `PART` для митниці). ІПН, контрагенти, номери ПН у `keep` не потрапляють.
   - У `fields` залишаються виключно цільові ознаки товару (бренд, категорія, фізичні виміри).
4. **Режим еталону (`Gold`)**:
   - Сканує весь масив через Rust-парсер (100k+ рядків за секунди).
   - Збирає домінуючі коди УКТЗЕД з кумулятивним покриттям $\ge 99\%$.
   - Витягує всі торгові марки та їхні фактичні варіанти написання з описів (`known:` з аліасами).
   - Витягує унікальні значення категорій (`values:`).
5. **Режим сирого файлу (`Raw`)**:
   - Аналізує зразки товарних описів евристикою. `--llm` просить схему в моделі.
   - Пропонує назву ринку, чернетку `include` з частих токенів опису, короткий `keep` і структуру полів.
   - `hs_codes` записує лише за домінантним префіксом; змішаний витяг залишає список порожнім.

## Файл ринку

Один yaml. Приклад — [`markets/_example.yaml`](markets/_example.yaml). Готові:

- [`markets/pet-feed.yaml`](markets/pet-feed.yaml) — корм, `Триплекс_1.xlsx`
- [`markets/steel-profile.yaml`](markets/steel-profile.yaml) — профіль, `ТПК Центр.xlsx`
- [`markets/thermal-insulation.yaml`](markets/thermal-insulation.yaml) — теплоізоляція, декларації ТІМ

Типи полів:

- `values` — список; спершу `keywords`, порожнє добирає LLM
- `brand` — спершу `known`, далі LLM
- `text` — лише LLM
- вимірники без LLM: `weight_kg`, `volume_l`, `dims`, `section`, `thickness_mm`, `length_m`, `pack_count`, `color_ral`, `quantity`

Межа ринку — префікси УКТЗЕД і ключові слова в описі, не колонки-відповіді аналітика.

## Вихідний xlsx

Три аркуші:

- **result** — рядки ринку: `keep`, опис, розібрані поля, `_check`
- **unique** — один рядок на кластер, згори найбільші. Тут правлять. Одна правка накриває весь кластер. Повтор: `--fixes` цей файл
- **out_of_market** — зведення відсіяного за кодом і причиною, плюс коротка вибірка

## Конфігурація LLM

За замовчуванням модель вимкнена. `--llm` бере `LLM_PROVIDER` з `.env` (`vertex`). Повторний прогін читає `markets/<ринок>.cache.jsonl` і в модель ідуть лише нові кластери.

```bash
adn parse "data/input/Триплекс_1.xlsx" --market markets/pet-feed.yaml --llm

# .env
LLM_PROVIDER=vertex
GOOGLE_CLOUD_PROJECT=
GOOGLE_CLOUD_LOCATION=us-central1
VERTEX_MODEL=gemini-2.5-flash
```

Автентифікація Vertex — ADC середовища (`gcloud auth application-default login`).
