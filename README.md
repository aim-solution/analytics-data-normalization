# ADN — розбір товарних описів

Одна команда. Один файл ринку. Розбір лише за колонкою опису / номенклатури.

Рядки (сотні тисяч) стискаються до унікальних текстів, ті — до кластерів (той самий опис, інші цифри). Правила знімають вагу, об’єм і розміри з кожного тексту. LLM бачить лише представників найбільших кластерів.

Версія **0.3.0**. Сценарій демо і відповіді на питання — [docs/handover.md](docs/handover.md).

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
```

Опції:

| Прапорець | Навіщо |
|---|---|
| `--market` | файл ринку |
| `--clusters 300` | скільки найбільших кластерів віддати в LLM |
| `--sample 50` | розібрати лише 50 кластерів — швидка демонстрація |
| `--no-llm` | тільки правила й ключові слова, без мережі |
| `--fixes попередній.xlsx` | забрати правки аналітика з аркуша `unique` |
| `--sync-yaml` | разом із `--fixes`: дописати нові аліаси брендів у yaml ринку |
| `--output шлях.xlsx` | куди писати; інакше `data/output/<ринок>/` |

## Ініціалізація ринку з еталону (`adn init`)

Якщо у вас вже є файл з історичною розміткою аналітика (еталонні колонки):

```bash
adn init "data/input/Триплекс_1.xlsx" -o markets/pet-feed.yaml
```

Команда:
1. Викликає LLM (або евристику з `--no-llm`) на шапці та 5 рядках зразка для визначення семантики колонок (`description`, `hs_code`, `keep`, `fields` та їхніх типів).
2. Сканує через Rust-парсер увесь файл (100k+ рядків за 1–2 с) і витягує:
   - Всі коди УКТЗЕД розмічених рядків (з покриттям $\ge 99\%$).
   - Всі бренди та їхні аліаси з описів (`known:`).
   - Унікальні значення категорій (`values:`).
3. Записує готовий `markets/<id>.yaml` на 40–80 рядків. Аналітику лишається лише переглянути його та вписати `market.include`.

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

Без `--no-llm` береться `LLM_PROVIDER` з `.env` (`none` або `vertex`). Повторний прогін читає `markets/<ринок>.cache.jsonl` і в модель ідуть лише нові кластери.

```bash
# .env
LLM_PROVIDER=none           # або vertex
GOOGLE_CLOUD_PROJECT=       # для vertex
GOOGLE_CLOUD_LOCATION=us-central1
VERTEX_MODEL=gemini-2.5-flash
```

Автентифікація Vertex — ADC середовища (`gcloud auth application-default login`).
