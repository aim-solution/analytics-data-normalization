"""Крок 1 — префільтр. Дешеві детерміновані правила, мета — 100% recall.
Відкинуті рядки не зникають: зберігаються з причиною відсіву."""
import re


class Prefilter:
    def __init__(self, cfg):
        self.hs = set(str(x) for x in cfg.get("hs_whitelist", []))
        self.req = [re.compile(p, re.I) for p in cfg.get("require_any", [])]
        self.exc = [re.compile(p, re.I) for p in cfg.get("exclude_any", [])]

    @staticmethod
    def _hs(v):
        if v is None:
            return ""
        try:
            return str(int(float(v)))
        except (TypeError, ValueError):
            return str(v).strip()

    def apply(self, rows):
        kept, dropped = [], []
        for r in rows:
            text = str(r.get("description") or "")
            hs = self._hs(r.get("hs_code"))
            if self.hs and hs not in self.hs:
                r["_drop_reason"] = f"HS {hs} поза білим списком"
                dropped.append(r); continue
            if self.req and not any(p.search(text) for p in self.req):
                r["_drop_reason"] = "немає ключових слів матеріалу"
                dropped.append(r); continue
            hit = next((p.pattern for p in self.exc if p.search(text)), None)
            if hit:
                r["_drop_reason"] = f"негативне правило: {hit}"
                dropped.append(r); continue
            r["hs_code_n"] = hs
            kept.append(r)
        return kept, dropped
