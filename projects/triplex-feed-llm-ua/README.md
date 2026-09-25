# Корм Триплекс — learn з порожнім словником аліасів

Задача: роздрібний корм собак і котів (УКТЗЕД 2309 10).  
Назви зібрані з тексту позицій. Аліаси порожні — їх пропонує `adn learn`.

Сесія до запуску: [obrobka-korm.md](obrobka-korm.md).

```bash
source .venv/bin/activate
adn learn --project projects/triplex-feed-llm-ua \
  --input "data/input/Триплекс_1.xlsx"
```
