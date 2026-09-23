# 05. Цільова архітектура 0.2.0

Ідея 0.1.0-alpha лишається: **один рушій, багато профілів**. Міняються шви, CLI і розділення «здати місяць» / «навчити словник».

## 1. Шари

```
┌─────────────────────────────────────────────────────────┐
│  CLI (Typer + Rich + Questionary)                       │
│  adn run | review | dict | project | eval | profile | … │
└───────────────────────────┬─────────────────────────────┘
                            │ тільки виклик бібліотеки, не копіпаста фаз
┌───────────────────────────▼─────────────────────────────┐
│  Application services                                    │
│  RunMonth · ApplyReview · BuildDict · LearnAliases · Eval│
└───────────────────────────┬─────────────────────────────┘
                            │
┌───────────────────────────▼─────────────────────────────┐
│  Engine (чисті фази)                                     │
│  ingest → prefilter → segment → match → resolve → validate│
│  Item — єдина структура позиції                          │
└───────────────────────────┬─────────────────────────────┘
                            │
┌───────────────┬───────────▼────────────┬────────────────┐
│ Profile I/O   │ Dictionary layers      │ Artifacts      │
│ yaml + parse  │ csv + fingerprint      │ xlsx / jsonl   │
└───────────────┴────────────────────────┴────────────────┘
```

Заборонено: нова логіка ринку в CLI; CLI лише оркеструє.

## 2. Розділення інференсу і навчання

| Процес | Команда | Мережа | Пише в словник? |
|---|---|---|---|
| Здача місяця | `adn run` | ні | ні (лише вихідний xlsx і кеш інференсу) |
| Рішення аналітика | `adn review apply` | ні | append manual / confirmed |
| Збірка робочого словника | `adn dict build` | ні | overwrite робочих csv |
| Пропозиції з еталону | `adn dict mine` | ні | proposed; apply — окремо |
| Пропозиції LLM | `adn learn` | лише якщо користувач дав ключ | proposed / llm після перевірок, **не** в здачу |

Так місяць відтворюваний: повторний `adn run` не залежить від того, чи був GCP.

## 3. Модель даних у рушії

0.1.0-alpha тягає словники `dict` між фазами. 0.2.0: явні типи (Pydantic v2, MIT).

Мінімальний контур:

- `Declaration` — канонічні поля після ingest + audit (`row_uid`, …)
- `Item` — фрагмент, індекс, матч, розміри, qty, flags
- `Match` — subbrand, kind, score, source (`manual_pattern` / `alias` / `cache` / `contextual` / `llm`)
- `RunSummary` — світлофор

Фаза: `(items, project) -> items` або `(rows, project) -> (kept, dropped)`. Тест може викликати сегментацію без xlsx на 6 тисяч рядків.

## 4. Профіль ринку

```
projects/<id>/
  project.yaml          # ім’я, версія схеми профілю
  source.yaml           # мапінг колонок + direction_map + sheet
  filters.yaml
  parse.yaml            # НОВЕ: підвал, split, шум, одиниці кількості
  schema.yaml           # вихідні імена ← канонічні поля
  rules.yaml
  validators.yaml
  dict/                 # шари як у 0.1.0-alpha + taxonomy_manual + product_index_manual
  cache/                # не в git
```

`projects/_template/` — порожні списки й коментарі «що заповнити». Пілот не є шаблоном.

Версія схеми профілю (`schema_version: 2`) дозволяє `adn project migrate`.

## 5. Словниковий контур (закрити дірки)

```
історія / labeling_queue / taxonomy_manual
        ↓
  taxonomy.csv (збірка)
        ↑
  taxonomy_manual перекриває рядок суббренда

аліаси: generated < llm < mined < manual
патерни фрагмента: patterns_manual (матч) + patterns_confirmed (черга)
індекс назв: product_index + learned + manual
```

Нова сутність з черги або з `new_entities_proposed.csv` має **два** законні фінали: ручний рядок у таксономії або негатив у `filters.yaml`. Глухого кута «додати нікуди» не лишається.

## 6. Події рішень аналітика (заділ 0.2.0 / паливо для 0.3.0)

Кожне застосування черги дописує **append-only** журнал поза робочими csv:

```
projects/<id>/var/review_events.jsonl
```

Поля: час, автор, `key_exact`, skeleton, дія (`ok` / `fix_pattern` / `fix_alias` / `new_subbrand` / `not_our_product`), суббренд, аліас, прапорці, хеш фрагмента. Без сирого ПІБ контрагента, якщо не потрібно — достатньо uid рядка.

0.2.0 **пише** журнал (S). Навчання на ньому — X, див. [09](09-dorozhnia-karta.md).

## 7. Що не переписуємо

- Відкритий формат словників (csv + yaml) — аналітик може відкрити в Excel.
- openpyxl як читач/писач xlsx (MIT), якщо не з’явиться доведена потреба в іншому MIT-стеку.
- Ідею семи перевірок LLM-кандидата.
- Відбиток словника на кеші.
