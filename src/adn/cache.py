"""Кеш рішень: fold(текст) / skeleton + хеш схеми полів."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class Cache:
    def __init__(self, path: Path | None, schema_hash: str):
        self.path = path
        self.schema_hash = schema_hash
        self._data: dict[tuple[str, str], dict] = {}
        self._dirty = False
        if path and path.exists():
            with path.open(encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if rec.get("schema") != schema_hash:
                        continue
                    key = rec.get("key")
                    level = rec.get("level") or "cluster"
                    if key:
                        self._data[(level, key)] = rec

    def get(self, key: str, level: str = "cluster") -> dict | None:
        rec = self._data.get((level, key))
        if not rec:
            return None
        return rec

    def put(self, key: str, level: str, fields: dict[str, Any], sources: dict[str, str]):
        rec = {
            "key": key,
            "level": level,
            "schema": self.schema_hash,
            "fields": fields,
            "sources": sources,
        }
        self._data[(level, key)] = rec
        self._dirty = True

    def save(self):
        if not self.path or not self._dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("w", encoding="utf-8") as f:
            for rec in self._data.values():
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._dirty = False
