"""Один yaml ринку: джерело, межа, поля розбору."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

MEASURE_KINDS = frozenset({
    "weight_kg", "volume_l", "dims", "thickness_mm", "length_m",
    "pack_count", "color_ral", "section", "quantity",
})
CATEGORICAL_KINDS = frozenset({"values", "brand", "text"})
KNOWN_KINDS = MEASURE_KINDS | CATEGORICAL_KINDS


class MarketError(ValueError):
    """Помилка в файлі ринку — текст для користувача, не traceback."""


@dataclass
class Field:
    name: str
    kind: str
    values: list[str] = field(default_factory=list)
    keywords: dict[str, str] = field(default_factory=dict)
    known: dict[str, list[str]] = field(default_factory=dict)
    per: str = "cluster"
    default: Any = None
    extra: dict = field(default_factory=dict)
    compiled: list = field(default_factory=list, repr=False)

    def output_columns(self) -> list[str]:
        if self.kind == "dims":
            cols = [self.extra[k] for k in ("thickness", "width", "length") if self.extra.get(k)]
            return cols or [self.name]
        if self.kind == "section":
            cols = []
            for k in ("type_column", "shape_column", "thickness_column", "length_column"):
                if self.extra.get(k):
                    cols.append(self.extra[k])
            cols.extend(self.extra.get("dims") or [])
            return cols
        if self.kind == "quantity":
            return [self.name, self.extra.get("unit_column", "Quantity unit")]
        return [self.name]


@dataclass
class Market:
    path: Path
    id: str
    title: str
    sheet: Any
    description: str
    hs_code: str | None
    keep: list[str]
    hs_codes: list[str]
    include: str | None
    exclude: str | None
    split_cfg: Any
    fields: list[Field]
    include_rx: Any = None
    exclude_rx: Any = None
    hs_prefixes: list[str] = field(default_factory=list)

    @property
    def split(self) -> bool:
        return bool(self.split_cfg)

    @property
    def schema_hash(self) -> str:
        payload = []
        for f in self.fields:
            payload.append({
                "name": f.name,
                "kind": f.kind,
                "values": f.values,
                "known": sorted(f.known),
                "per": f.per,
                "extra": {k: f.extra[k] for k in sorted(f.extra) if k != "compiled"},
            })
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def all_output_columns(self) -> list[str]:
        seen, cols = set(), []
        for f in self.fields:
            for c in f.output_columns():
                if c not in seen:
                    seen.add(c)
                    cols.append(c)
        return cols

    def cache_path(self) -> Path:
        return self.path.with_suffix(".cache.jsonl")


def _as_pattern(raw) -> str | None:
    if raw is None or raw is False:
        return None
    if isinstance(raw, list):
        parts = [str(x).strip() for x in raw if str(x).strip()]
        return "|".join(f"(?:{p})" for p in parts) if parts else None
    s = str(raw).strip()
    return s or None


def _infer_kind(name: str, spec: dict) -> str:
    if spec.get("kind"):
        return str(spec["kind"]).strip()
    if spec.get("known") is not None:
        return "brand"
    if spec.get("values") is not None:
        return "values"
    if name in ("dims", "section") or spec.get("thickness") or spec.get("shapes"):
        return name if name in MEASURE_KINDS else "text"
    return "text"


def _default_per(kind: str, spec: dict) -> str:
    if spec.get("per"):
        return str(spec["per"]).strip()
    return "text" if kind in MEASURE_KINDS else "cluster"


def _load_field(name: str, spec: Any) -> Field:
    if spec is None:
        spec = {}
    if not isinstance(spec, dict):
        raise MarketError(f"поле {name!r}: очікується відповідність, не {type(spec).__name__}")
    kind = _infer_kind(name, spec)
    if kind not in KNOWN_KINDS:
        raise MarketError(
            f"поле {name!r}: невідомий kind {kind!r}. "
            f"Доступні: {', '.join(sorted(KNOWN_KINDS))}"
        )
    values = [str(v) for v in (spec.get("values") or [])]
    keywords = spec.get("keywords") or {}
    if not isinstance(keywords, dict):
        raise MarketError(f"поле {name!r}: keywords має бути словником значення → шаблон")
    keywords = {str(k): str(v) for k, v in keywords.items() if v}
    for val in keywords:
        if values and val not in values:
            raise MarketError(
                f"поле {name!r}: keywords ключ {val!r} не входить у values"
            )
    known = spec.get("known") or {}
    if not isinstance(known, dict):
        raise MarketError(f"поле {name!r}: known має бути словником бренд → [аліаси]")
    known_norm = {}
    for brand, aliases in known.items():
        if isinstance(aliases, str):
            aliases = [aliases]
        known_norm[str(brand)] = [str(a) for a in (aliases or []) if str(a).strip()]
    extra = {k: v for k, v in spec.items()
             if k not in {"kind", "values", "keywords", "known", "per", "default"}}
    f = Field(
        name=name,
        kind=kind,
        values=values,
        keywords=keywords,
        known=known_norm,
        per=_default_per(kind, spec),
        default=spec.get("default"),
        extra=extra,
    )
    if f.per not in {"cluster", "text"}:
        raise MarketError(f"поле {name!r}: per має бути cluster або text, не {f.per!r}")
    compiled = []
    for val, pat in keywords.items():
        try:
            compiled.append((re.compile(pat, re.I), val))
        except re.error as e:
            raise MarketError(f"поле {name!r}: невалідний шаблон для {val!r}: {e}") from e
    f.compiled = compiled
    return f


def load_market(path: str | Path) -> Market:
    path = Path(path)
    if not path.exists():
        raise MarketError(f"немає файла ринку: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise MarketError(f"не вдалося прочитати {path}: {e}") from e
    if not isinstance(raw, dict):
        raise MarketError(f"{path}: корінь має бути відповідністю")

    inp = raw.get("input") or {}
    if not isinstance(inp, dict):
        raise MarketError("блок input має бути відповідністю")
    description = inp.get("description")
    if not description:
        raise MarketError("input.description — колонка опису, обов'язкова")
    scope = raw.get("market") or {}
    if not isinstance(scope, dict):
        raise MarketError("блок market має бути відповідністю")

    fields_raw = raw.get("fields") or {}
    if not isinstance(fields_raw, dict) or not fields_raw:
        raise MarketError("потрібен блок fields з хоча б одним полем")
    fields = [_load_field(str(name), spec) for name, spec in fields_raw.items()]

    include = _as_pattern(scope.get("include"))
    exclude = _as_pattern(scope.get("exclude"))
    hs_codes = [str(x).strip() for x in (scope.get("hs_codes") or []) if str(x).strip()]
    try:
        include_rx = re.compile(include, re.I) if include else None
        exclude_rx = re.compile(exclude, re.I) if exclude else None
    except re.error as e:
        raise MarketError(f"market.include / exclude: невалідний шаблон: {e}") from e

    keep = [str(c) for c in (inp.get("keep") or []) if str(c).strip()]
    return Market(
        path=path,
        id=path.stem,
        title=str(raw.get("title") or path.stem),
        sheet=inp.get("sheet", 0),
        description=str(description),
        hs_code=(str(inp["hs_code"]) if inp.get("hs_code") else None),
        keep=keep,
        hs_codes=hs_codes,
        include=include,
        exclude=exclude,
        split_cfg=raw.get("split", False),
        fields=fields,
        include_rx=include_rx,
        exclude_rx=exclude_rx,
        hs_prefixes=hs_codes,
    )


def draft_yaml(
    *,
    title: str,
    sheet: Any,
    description: str,
    hs_code: str | None,
    keep: list[str] | None = None,
    split: bool = False,
) -> str:
    sheet_s = json.dumps(sheet, ensure_ascii=False)
    desc_s = json.dumps(description, ensure_ascii=False)
    hs_s = json.dumps(hs_code, ensure_ascii=False) if hs_code else "null"
    keep_cols = keep or []
    if keep_cols:
        keep_block = "  keep:\n" + "\n".join(
            f"    - {json.dumps(k, ensure_ascii=False)}" for k in keep_cols
        )
    else:
        keep_block = "  keep: []"
    split_s = "true" if split else "false"
    return (
        f"title: {title or 'Новий ринок'}\n"
        f"input:\n"
        f"  sheet: {sheet_s}\n"
        f"  description: {desc_s}\n"
        f"  hs_code: {hs_s}\n"
        f"{keep_block}\n"
        f"market:\n"
        f"  # префікси коду УКТЗЕД; порожній список — не фільтрувати за кодом\n"
        f"  hs_codes: []\n"
        f"  include: \"\"\n"
        f"  exclude: \"\"\n"
        f"# false — один рядок = одна позиція (накладні).\n"
        f"# true — кілька товарів в одному описі (митні декларації).\n"
        f"# або: {{mode: single, footer_cut: ';\\\\s*GTIN|;\\\\s*IDBY'}}\n"
        f"split: {split_s}\n"
        f"fields:\n"
        f"  # Type:\n"
        f"  #   values: [Приклад]\n"
        f"  #   keywords:\n"
        f"  #     Приклад: \"ключове|слово\"\n"
        f"  # ТМ:\n"
        f"  #   kind: brand\n"
        f"  #   known:\n"
        f"  #     Назва: [Аліас, Alias]\n"
        f"  # \"Вага за штуку, кг\":\n"
        f"  #   kind: weight_kg\n"
    )
