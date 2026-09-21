"""Кеш рішень за патерном фрагмента. Саме він розриває лінійну залежність
обсягу роботи від кількості рядків: рішення ухвалюється раз на патерн."""
import json, os
from .textnorm import key_exact


class PatternCache:
    """Кеш рішень за ТОЧНИМ текстом позиції.

    Ключем був скелет (цифри -> '#') — і це давало хибні призначення: «IZOVAT
    Roof R80» і «IZOVAT Roof R30» мають однаковий скелет, тож у кеш потрапляв
    перший, а решта рядків діставала його суббренд. На грудні 2024 так було
    зіпсовано 163 рядки з 1075.

    Прив'язаний до відбитка словників: щойно словник змінився, кеш вважається
    недійсним і скидається сам. Раніше це доводилось робити руками — і забути
    означало, що нові аліаси мовчки не діяли."""

    def __init__(self, path, fingerprint=None):
        self.path = path
        self.fingerprint = fingerprint
        self.data = {}
        self.invalidated = False
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    blob = json.load(f)
            except (ValueError, OSError):
                blob = {}
            if isinstance(blob, dict) and "entries" in blob:
                if fingerprint is None or blob.get("fingerprint") == fingerprint:
                    self.data = blob["entries"]
                else:
                    self.invalidated = True
            elif blob:
                self.invalidated = True      # старий формат без відбитка
        self.hits = 0
        self.misses = 0

    @staticmethod
    def key(fragment):
        return key_exact(fragment)

    def get(self, fragment):
        v = self.data.get(self.key(fragment))
        if v is None:
            self.misses += 1
        else:
            self.hits += 1
        return v

    def put(self, fragment, value):
        self.data[self.key(fragment)] = value

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"fingerprint": self.fingerprint, "entries": self.data},
                      f, ensure_ascii=False, indent=0)
