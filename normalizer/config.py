"""Завантаження профілю проєкту. Рушій не знає нічого про конкретний ринок."""
import csv, hashlib, os, yaml

from .textnorm import fold


class Project:
    def __init__(self, path):
        self.path = path
        self.name = os.path.basename(path.rstrip("/"))
        self.source = self._yaml("source.yaml")
        self.filters = self._yaml("filters.yaml")
        self.schema = self._yaml("schema.yaml")
        self.rules = self._yaml("rules.yaml")
        self.validators = self._yaml("validators.yaml")
        self.parse = self._yaml("parse.yaml", optional=True)
        meta = self._yaml("project.yaml", optional=True) or {}
        self.schema_version = int(meta.get("schema_version") or 1)
        self.title = meta.get("title") or self.name
        self.taxonomy = self._csv("dict/taxonomy.csv", key="subbrand")
        for r in self._csv_rows("dict/taxonomy_manual.csv"):
            if r.get("subbrand"):
                self.taxonomy[r["subbrand"]] = r
        self.aliases = self._load_aliases()
        self.product_index = {
            (r["subbrand"], int(r["thickness"])): r["product_name"]
            for rel in ("dict/product_index.csv", "dict/product_index_learned.csv",
                        "dict/product_index_manual.csv")
            for r in self._csv_rows(rel)
            if r.get("subbrand") and r.get("thickness")
        }
        self.patterns = {r["pattern"]: r for r in self._csv_rows("dict/patterns_manual.csv")}
        self.confirmed = {r["pattern"]: r for r in self._csv_rows("dict/patterns_confirmed.csv")}
        self.brand_by_party = {r["party_folded"]: r["brand"]
                               for r in self._csv_rows("dict/brand_by_party.csv")}
        self.by_brand = {}
        for sb, r in self.taxonomy.items():
            self.by_brand.setdefault(r.get("brand", ""), []).append(sb)
        self.fingerprint = self._fingerprint()
        self.taxonomy_fingerprint = self._fingerprint(
            ("dict/taxonomy.csv", "dict/taxonomy_manual.csv"))

    def _fingerprint(self, files=None):
        """Відбиток словників і правил. Змінився — кеш рішень недійсний."""
        h = hashlib.sha256()
        for rel in files or ("dict/taxonomy.csv", "dict/aliases.csv", "dict/product_index.csv",
                             "dict/aliases_manual.csv", "dict/aliases_mined.csv",
                             "dict/aliases_llm.csv",
                             "dict/patterns_manual.csv", "dict/patterns_confirmed.csv",
                             "dict/product_index_learned.csv", "dict/product_index_manual.csv",
                             "dict/taxonomy_manual.csv", "dict/brand_by_party.csv",
                             "rules.yaml", "parse.yaml"):
            path = os.path.join(self.path, rel)
            if os.path.exists(path):
                with open(path, "rb") as f:
                    h.update(rel.encode()); h.update(f.read())
        return h.hexdigest()[:16]

    def _yaml(self, rel, optional=False):
        path = os.path.join(self.path, rel)
        if not os.path.exists(path):
            if optional:
                return {}
            raise FileNotFoundError(path)
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}

    def _csv_rows(self, rel):
        p = os.path.join(self.path, rel)
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def _csv(self, rel, key):
        return {r[key]: r for r in self._csv_rows(rel) if r.get(key)}

    def _load_aliases(self):
        """Шари: generated < llm < mined < manual. Matcher читає це одразу, без dict build."""
        aliases = {}
        for r in self._csv_rows("dict/aliases.csv"):
            key = r.get("alias_folded") or fold(r.get("alias"))
            if key:
                aliases[key] = r
        for rel, origin in (("dict/aliases_llm.csv", "llm"),
                            ("dict/aliases_mined.csv", "mined"),
                            ("dict/aliases_manual.csv", "manual")):
            for r in self._csv_rows(rel):
                raw = r.get("alias") or r.get("alias_folded")
                if not raw or not r.get("subbrand"):
                    continue
                key = fold(raw)
                if len(key) < 3:
                    continue
                aliases[key] = {
                    "alias_folded": key,
                    "subbrand": r["subbrand"].strip(),
                    "origin": origin,
                }
        return aliases
