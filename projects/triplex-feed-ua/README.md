# Корм Триплекс — профіль під задачу аналітиків

Сирий файл той самий: `data/input/Триплекс_1.xlsx`.  
Повний каталог (наповнювач, вет, іграшки) — `triplex-pet-ua`.  
Тут лише зріз **Type = Корм для тварин**, зерно = **ТМ** (6 брендів), як у півоті `Лист1`.

```bash
source .venv/bin/activate
adn project check --project projects/triplex-feed-ua \
  --input "data/input/Триплекс_1.xlsx"
adn run --project projects/triplex-feed-ua \
  --input "data/input/Триплекс_1.xlsx" --full --yes
```

Репорт сесії: [obrobka-korm.md](obrobka-korm.md).
