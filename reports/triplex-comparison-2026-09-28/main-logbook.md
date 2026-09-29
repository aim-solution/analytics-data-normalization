# Логбук main

Робочі файли цієї теки прибрано. Нижче лишився запис команд і рішень.

- Підготовка: commit 28bd40c52de59aa2166da565cd3942640a29cbaa. Ізольований managed worktree; оригінальна гілка та попередні результати збережені.
- Інтерфейс: python run.py; adn відсутній. Профіль ринку потрібно підготувати YAML/CSV. Вбудований профіль лише для теплоізоляції.
- Читання контракту: main не читає parse.yaml і taxonomy_manual.csv; спільний словник буде у підтримуваних обома версіями taxonomy.csv / aliases.csv.
- Початкове профілювання джерела запущено; дані еталона не передаються matcher.

## Ітерація 1

Початок: 2026-09-28T12:29:10.605646+03:00. Повний оригінальний файл, без кешу, без LLM.

Команда: `/Users/elijah/Projects/work/aim/analytics-data-normalization/.venv/bin/python /Users/elijah/.codex/worktrees/triplex-main-comparison/analytics-data-normalization/run.py --project /Users/elijah/Projects/work/aim/analytics-data-normalization/reports/triplex-comparison-2026-09-28/main/profile --input /Users/elijah/Projects/work/aim/analytics-data-normalization/data/input/Триплекс_1.xlsx --output /Users/elijah/Projects/work/aim/analytics-data-normalization/reports/triplex-comparison-2026-09-28/main/iteration-1.xlsx --no-cache --llm none`

Завершено: код 0; wall-clock 69.208 с; файл 28322215 байт.

Аналітичне уточнення після baseline: додати 2309905100, вимагати ознаку собаки/кота в описі, виключити пробники. Це калібрування на цій книзі, не незалежний тест на новому місяці. Словник брендів не змінено.

## Ітерація 2

Початок: 2026-09-28T12:31:27.730914+03:00. Повний оригінальний файл, без кешу, без LLM.

Команда: `/Users/elijah/Projects/work/aim/analytics-data-normalization/.venv/bin/python /Users/elijah/.codex/worktrees/triplex-main-comparison/analytics-data-normalization/run.py --project /Users/elijah/Projects/work/aim/analytics-data-normalization/reports/triplex-comparison-2026-09-28/main/profile --input /Users/elijah/Projects/work/aim/analytics-data-normalization/data/input/Триплекс_1.xlsx --output /Users/elijah/Projects/work/aim/analytics-data-normalization/reports/triplex-comparison-2026-09-28/main/iteration-2.xlsx --no-cache --llm none`

Завершено: код 0; wall-clock 66.732 с; файл 28193720 байт.

Уточнення 2 виявило регресію: еталон включає 3493 інші пробники у корм. Відкликано загальне виключення «пробник». Два спірні рядки Others лишаємо як явне розходження, не підганяємо точковими винятками. Через цю перевірку потрібно три, а не дві ітерації.

## Ітерація 3

Початок: 2026-09-28T12:33:23.545425+03:00. Повний оригінальний файл, без кешу, без LLM.

Команда: `/Users/elijah/Projects/work/aim/analytics-data-normalization/.venv/bin/python /Users/elijah/.codex/worktrees/triplex-main-comparison/analytics-data-normalization/run.py --project /Users/elijah/Projects/work/aim/analytics-data-normalization/reports/triplex-comparison-2026-09-28/main/profile --input /Users/elijah/Projects/work/aim/analytics-data-normalization/data/input/Триплекс_1.xlsx --output /Users/elijah/Projects/work/aim/analytics-data-normalization/reports/triplex-comparison-2026-09-28/main/iteration-3.xlsx --no-cache --llm none`

Завершено: код 0; wall-clock 68.822 с; файл 28341611 байт.

Фінальна перевірка: 3 ітерації завершені. Початковий profile-iteration-1 реконструйовано з незмінного seed-profile; знімки 2 і 3 збережено перед запуском. Еталон позитивів покритий повністю; два пробники Others лишаються неоднозначними.
