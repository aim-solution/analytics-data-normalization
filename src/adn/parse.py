"""Оркестрація: рядок → текст → кластер → поля → xlsx."""
from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from adn.cache import Cache
from adn.group import add_text, build_clusters, fold
from adn.keywords import apply_keywords
from adn.llm import NoopLLM, validate_llm
from adn.market import CATEGORICAL_KINDS, MEASURE_KINDS, Field, Market
from adn.measures import apply_measures
from adn.read import iter_rows
from adn.scope import drop_reason, hs_norm
from adn.split import Splitter
from adn.write import write_workbook

EMPTY = (None, "", )


def _same_fix_value(current, incoming) -> bool:
    """True, якщо значення з unique збігається з уже розібраним — джерело не чіпаємо."""
    if current in EMPTY:
        return False
    if current == incoming:
        return True
    try:
        return float(current) == float(incoming)
    except (TypeError, ValueError):
        return str(current).strip() == str(incoming).strip()


@dataclass
class Parsed:
    fields: dict[str, Any] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)
    checks: list[str] = field(default_factory=list)


@dataclass
class Summary:
    output: Path
    rows: int = 0
    in_market: int = 0
    out_of_market: int = 0
    texts: int = 0
    clusters: int = 0
    llm_clusters: int = 0
    llm_calls: int = 0
    llm_coverage: float = 0.0
    result_rows: int = 0
    phases: dict[str, float] = field(default_factory=dict)


@dataclass
class FixRow:
    fields: dict[str, Any]
    representative: str = ""


def _merge(dst: Parsed, values: dict, sources: dict, checks: list[str] | None = None):
    for k, v in values.items():
        if v in EMPTY:
            continue
        if dst.fields.get(k) in EMPTY:
            dst.fields[k] = v
            dst.sources[k] = sources.get(k, "rule")
    if checks:
        dst.checks.extend(checks)


def _categorical(fields: list[Field], per: str) -> list[Field]:
    return [f for f in fields if f.kind in CATEGORICAL_KINDS and f.per == per]


def _measures(fields: list[Field]) -> list[Field]:
    return [f for f in fields if f.kind in MEASURE_KINDS]


def _empty_llm_fields(parsed: Parsed, fields: list[Field]) -> list[Field]:
    out = []
    for f in fields:
        if f.kind not in CATEGORICAL_KINDS or f.per != "cluster":
            continue
        if parsed.fields.get(f.name) in EMPTY:
            out.append(f)
    return out


def _apply_defaults(parsed: Parsed, fields: list[Field]):
    for f in fields:
        if f.default in EMPTY:
            continue
        for col in f.output_columns():
            if parsed.fields.get(col) in EMPTY:
                parsed.fields[col] = f.default
                parsed.sources[col] = "default"


def _missing_checks(parsed: Parsed, columns: list[str]):
    missing = [c for c in columns if parsed.fields.get(c) in EMPTY]
    if missing:
        parsed.checks.append("порожнє: " + ", ".join(missing))


def load_fixes(path: Path, market: Market) -> dict[str, FixRow]:
    """Правки аналітика з аркуша unique попереднього виходу."""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    if "unique" not in wb.sheetnames:
        wb.close()
        raise ValueError(f"у {path} немає аркуша unique")
    ws = wb["unique"]
    it = ws.iter_rows(values_only=True)
    headers = [str(h) if h is not None else "" for h in next(it)]
    pos = {h: i for i, h in enumerate(headers) if h}
    cols = [c for c in market.all_output_columns() if c in pos]
    cluster_i = pos.get("_cluster")
    repr_i = pos.get("Представник")
    out: dict[str, FixRow] = {}
    for row in it:
        if cluster_i is None:
            continue
        key = row[cluster_i] if cluster_i < len(row) else None
        if not key:
            continue
        fields = {}
        for c in cols:
            val = row[pos[c]] if pos[c] < len(row) else None
            if val not in EMPTY:
                fields[c] = val
        representative = ""
        if repr_i is not None and repr_i < len(row) and row[repr_i] not in EMPTY:
            representative = str(row[repr_i])
        if fields:
            out[str(key)] = FixRow(fields=fields, representative=representative)
    wb.close()
    return out


def _unique_rows(clusters, by_cluster: dict[str, Parsed], by_text: dict[str, Parsed],
                 columns: list[str], total: int, llm_keys: set[str]) -> tuple[list[str], list[list]]:
    headers = ["#", "Входжень", "Частка", "Кум. частка", "Представник", *columns]
    headers += [f"_src:{c}" for c in columns]
    headers += ["_check", "_cluster"]
    rows, run = [], 0
    for i, cl in enumerate(clusters, start=1):
        parsed = by_text.get(fold(cl.representative)) or by_cluster.get(cl.key) or Parsed()
        run += cl.count
        share = cl.count / total if total else 0
        cum = run / total if total else 0
        check = "; ".join(dict.fromkeys(parsed.checks))
        if (cl.key not in llm_keys and "поза топ-N" not in check
                and any(parsed.fields.get(c) in EMPTY for c in columns)):
            check = (check + "; поза топ-N").strip("; ")
        row = [i, cl.count, round(share, 6), round(cum, 6), cl.representative]
        row += [parsed.fields.get(c) for c in columns]
        row += [parsed.sources.get(c) for c in columns]
        row += [check or None, cl.key]
        rows.append(row)
    return headers, rows


def _dropped_rows(summary_counter: Counter, samples: list) -> tuple[list[str], list[list]]:
    headers = ["Причина", "Код (4)", "Рядків", "Приклад"]
    rows = []
    for (reason, hs4), n in summary_counter.most_common():
        example = next((s[2] for s in samples if s[0] == reason and s[1] == hs4), "")
        rows.append([reason, hs4, n, example[:240]])
    if samples:
        rows.append(["", "", "", ""])
        rows.append(["вибірка", "рядок", "код", "опис"])
        for reason, hs4, text, n in samples[:25]:
            rows.append([reason, n, hs4, text[:400]])
    return headers, rows


def default_output(input_path: Path, market: Market, root: Path | None = None) -> Path:
    root = root or Path.cwd()
    ts = datetime.now().strftime("%Y-%m-%d_%H%M")
    out_dir = root / "data" / "output" / market.id
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / f"{input_path.stem}__parse_{ts}.xlsx"


def run(
    input_path: str | Path,
    market: Market,
    *,
    clusters: int = 300,
    sample: int | None = None,
    llm=None,
    fixes: dict[str, FixRow] | None = None,
    output: str | Path | None = None,
    use_cache: bool = True,
    root: Path | None = None,
) -> Summary:
    input_path = Path(input_path)
    root = root or Path.cwd()
    llm = llm or NoopLLM()
    splitter = Splitter(market.split_cfg)
    cache = Cache(market.cache_path() if use_cache else None, market.schema_hash)
    columns = market.all_output_columns()
    measure_fields = _measures(market.fields)
    cat_text = _categorical(market.fields, "text")
    cat_cluster = _categorical(market.fields, "cluster")
    limit = sample if sample is not None else clusters

    t0 = time.perf_counter()
    texts: dict = {}
    dropped = Counter()
    samples = []
    total = 0
    in_market = 0
    for row in iter_rows(input_path, market):
        total += 1
        reason = drop_reason(row.description, row.hs_code, market)
        if reason:
            hs4 = hs_norm(row.hs_code)[:4]
            dropped[(reason, hs4)] += 1
            if len(samples) < 25:
                samples.append((reason, hs4, row.description, row.n))
            continue
        in_market += 1
        for frag in splitter.fragments(row.description):
            add_text(texts, frag)
    t_read = time.perf_counter()
    cluster_list = build_clusters(texts)
    if sample is not None:
        cluster_list = cluster_list[:sample]
        keep_keys = {t for c in cluster_list for t in c.texts}
        texts = {k: v for k, v in texts.items() if k in keep_keys}

    t_group = time.perf_counter()
    by_text: dict[str, Parsed] = {}
    for key, stat in texts.items():
        parsed = Parsed()
        v, s, c = apply_measures(stat.sample, measure_fields)
        _merge(parsed, v, s, c)
        v, s, c = apply_keywords(stat.sample, cat_text)
        _merge(parsed, v, s, c)
        cached = cache.get(key, "text")
        if cached:
            src = {k: "cache" for k in (cached.get("fields") or {})}
            _merge(parsed, cached.get("fields") or {}, {**src, **(cached.get("sources") or {})})
        by_text[key] = parsed

    by_cluster: dict[str, Parsed] = {}
    for cl in cluster_list:
        parsed = Parsed()
        v, s, c = apply_keywords(cl.representative, cat_cluster)
        _merge(parsed, v, s, c)
        cached = cache.get(cl.key, "cluster")
        if cached:
            src = {k: "cache" for k in (cached.get("fields") or {})}
            _merge(parsed, cached.get("fields") or {}, {**src, **(cached.get("sources") or {})})
        if fixes and cl.key in fixes:
            for k, v in fixes[cl.key].fields.items():
                if v in EMPTY:
                    continue
                current = parsed.fields.get(k)
                if _same_fix_value(current, v):
                    continue
                parsed.fields[k] = v
                parsed.sources[k] = "fix"
        by_cluster[cl.key] = parsed

    t_rules = time.perf_counter()
    llm_items = []
    llm_index = []
    for cl in cluster_list[:limit]:
        empty = _empty_llm_fields(by_cluster[cl.key], market.fields)
        if empty:
            llm_items.append((cl.representative, empty))
            llm_index.append((cl, empty))
    filled = llm.fill(llm_items) if llm_items else []
    llm_calls = len(llm_items)
    llm_keys = {cl.key for cl in cluster_list[:limit]}
    for (cl, empty), raw in zip(llm_index, filled):
        vals = raw if isinstance(raw, dict) and not raw.get("_error") else {}
        vals = validate_llm(vals, empty)
        if not vals:
            continue
        _merge(by_cluster[cl.key], vals, {k: "llm" for k in vals})
        cache.put(cl.key, "cluster", dict(by_cluster[cl.key].fields), dict(by_cluster[cl.key].sources))

    for cl in cluster_list:
        parsed = by_cluster[cl.key]
        _apply_defaults(parsed, cat_cluster)
        _missing_checks(parsed, [f.name for f in cat_cluster])
        if cl.key not in llm_keys:
            empty_left = [f.name for f in cat_cluster if parsed.fields.get(f.name) in EMPTY]
            if empty_left:
                parsed.checks.append("поза топ-N")

    for key, stat in texts.items():
        parsed = by_text[key]
        cl_parsed = by_cluster.get(stat.cluster) or Parsed()
        for f in cat_cluster:
            if parsed.fields.get(f.name) in EMPTY and cl_parsed.fields.get(f.name) not in EMPTY:
                parsed.fields[f.name] = cl_parsed.fields[f.name]
                parsed.sources[f.name] = cl_parsed.sources.get(f.name, "keyword")
        _apply_defaults(parsed, market.fields)
        for chk in cl_parsed.checks:
            if chk not in parsed.checks:
                parsed.checks.append(chk)
        _missing_checks(parsed, columns)

    t_llm = time.perf_counter()
    cache.save()
    llm_count = sum(c.count for c in cluster_list[:limit])
    coverage = llm_count / in_market if in_market else 0.0

    out_path = Path(output) if output else default_output(input_path, market, root)
    unique_headers, unique_rows = _unique_rows(
        cluster_list, by_cluster, by_text, columns, in_market, llm_keys)
    dropped_headers, dropped_rows = _dropped_rows(dropped, samples)

    sample_clusters = {c.key for c in cluster_list} if sample is not None else None
    result_headers = ["_source_row"]
    if market.hs_code:
        result_headers.append(market.hs_code)
    result_headers += list(market.keep)
    result_headers += ["Опис", *columns, "_check"]

    def result_iter():
        for row in iter_rows(input_path, market):
            if drop_reason(row.description, row.hs_code, market):
                continue
            frags = splitter.fragments(row.description)
            for frag in frags:
                key = fold(frag)
                stat = texts.get(key)
                if sample_clusters is not None and (not stat or stat.cluster not in sample_clusters):
                    continue
                parsed = by_text.get(key) or Parsed()
                rec = [row.n]
                if market.hs_code:
                    rec.append(row.hs_code)
                rec += [row.keep.get(c) for c in market.keep]
                rec += [frag]
                rec += [parsed.fields.get(c) for c in columns]
                rec += ["; ".join(dict.fromkeys(parsed.checks)) or None]
                yield rec

    result_n = write_workbook(
        out_path,
        result_headers=result_headers,
        result_rows=result_iter(),
        unique_headers=unique_headers,
        unique_rows=unique_rows,
        dropped_headers=dropped_headers,
        dropped_rows=dropped_rows,
    )
    t_write = time.perf_counter()
    return Summary(
        output=out_path,
        rows=total,
        in_market=in_market,
        out_of_market=total - in_market,
        texts=len(texts),
        clusters=len(cluster_list),
        llm_clusters=min(limit, len(cluster_list)),
        llm_calls=llm_calls,
        llm_coverage=coverage,
        result_rows=result_n,
        phases={
            "читання": t_read - t0,
            "межа": t_group - t_read,
            "правила": t_rules - t_group,
            "LLM": t_llm - t_rules,
            "запис": t_write - t_llm,
        },
    )
