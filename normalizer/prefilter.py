"""Крок 1 — префільтр. Дешеві детерміновані правила, мета — 100% recall.
Відкинуті рядки не зникають: зберігаються з причиною відсіву."""
import re


class Prefilter:
    def __init__(self, cfg):
        self.hs = set(str(x) for x in cfg.get("hs_whitelist", []))
        self.req = [re.compile(p, re.I) for p in cfg.get("require_any", [])]
        self.exc = [re.compile(p, re.I) for p in cfg.get("exclude_any", [])]
        # Канон hint_columns → точне значення (напр. Type: Корм для тварин).
        self.require_hint = {
            str(k): str(v).strip()
            for k, v in (cfg.get("require_hint") or {}).items()
            if v not in (None, "")
        }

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
            miss = next(
                (k for k, expect in self.require_hint.items()
                 if str(r.get(f"_hint_{k}") or "").strip().casefold() != expect.casefold()),
                None,
            )
            if miss:
                r["_drop_reason"] = f"підказка {miss} не «{self.require_hint[miss]}»"
                dropped.append(r); continue
            if self.req and not any(p.search(text) for p in self.req):
                r["_drop_reason"] = "немає жодного ключового слова з filters.yaml (require_any)"
                dropped.append(r); continue
            hit = next((p.pattern for p in self.exc if p.search(text)), None)
            if hit:
                r["_drop_reason"] = f"негативне правило: {hit}"
                dropped.append(r); continue
            r["hs_code_n"] = hs
            kept.append(r)
        return kept, dropped
