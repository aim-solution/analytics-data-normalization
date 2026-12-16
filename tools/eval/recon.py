"""Звірка результату adn з еталоном на вибірці: лише ключі вибірки, з обох боків однаково.

Метрики, стійкі до малої вибірки: відсів (ключі в / поза ринком), точність характеристик позицій,
обсяги по ключах (абсолютна різниця), а не лише відсоток від суми.
"""

from __future__ import annotations

import re
from pathlib import Path

import polars as pl
from markets import PLASTICS_TYPE, Market

_NUM = re.compile(r"\d+(?:[.,]\d+)?")


def number(value) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace(" ", "").replace(" ", "").replace(",", "."))
    except ValueError:
        return None


def included(adn: pl.DataFrame) -> pl.DataFrame:
    return adn.filter(pl.col("include").cast(pl.String).str.to_lowercase().is_in(["true", "1"]))


def unit_kind(unit) -> str | None:
    if not unit:
        return None
    u = str(unit).casefold().replace(" ", "").replace(".", "").replace("³", "3").replace("²", "2")
    u = u.translate(str.maketrans("мкв", "mkv"))
    if u in {"m3", "kubm", "mkub", "kub"} or u.endswith("m3"):
        return "m3"
    if u in {"m2", "kvm", "mkv", "sqm"} or u.endswith("m2"):
        return "m2"
    if u in {"pcs", "шт", "sht", "pc", "лист", "листів", "листи", "аркуш", "арк", "sheet", "sheets", "штук"}:
        return "pcs"
    return None


def catalog_values(path: Path, column: str) -> dict[str, float]:
    """Значення research з аркуша Catalog (довідник: adn_group + колонка характеристики)."""
    try:
        cat = pl.read_excel(path, sheet_name="Catalog")
    except Exception:
        return {}
    if "adn_group" not in cat.columns or column not in cat.columns:
        return {}
    out = {}
    for row in cat.iter_rows(named=True):
        value = number(row.get(column))
        if value:
            out[str(row["adn_group"])] = value
    return out


def filter_quality(keys: dict, adn_keys: set[str]) -> tuple[list[str], set[str], set[str]]:
    """Ключі вибірки: у ринку за еталоном (in) і поза ним (out) — що з них лишив adn."""
    inside, outside = set(keys["in"]), set(keys["out"])
    missed = inside - adn_keys
    extra = adn_keys & outside
    return (
        [
            f"Відсів: у ринку {len(inside)}, поза ринком {len(outside)} ключів вибірки",
            f"  пропущено (є в еталоні, немає в adn): {len(missed)}",
            f"  зайве (adn лишив, в еталоні немає): {len(extra)}",
        ],
        missed,
        extra,
    )


# ── Пластики ─────────────────────────────────────────────────────────────────


def _size(text) -> str | None:
    if not text:
        return None
    found = [float(n.replace(",", ".")) for n in _NUM.findall(str(text).split(";")[0])]
    if len(found) < 2:
        return None
    a, b = sorted(found[:2])
    return f"{a:g}x{b:g}"


def _same_brand(a, b) -> bool:
    norm = lambda s: re.sub(r"[^0-9a-zа-яіїєґ]", "", str(s).casefold())  # noqa: E731
    return bool(a) and bool(b) and (norm(a) in norm(b) or norm(b) in norm(a))


def recon_plastics(market: Market, sample: Path, adn_path: Path, keys: dict) -> list[str]:
    ref = pl.read_excel(sample / "reference.xlsx")
    ref = ref.with_columns(market.ref_key(ref).alias("key"))
    adn = included(pl.read_excel(adn_path, sheet_name="data"))
    adn = adn.with_columns(market.raw_key(adn).alias("key"))
    lines, missed, extra = filter_quality(keys, set(adn["key"]))

    got = []
    for row in adn.iter_rows(named=True):
        qty, kind = number(row.get("item_quantity")), unit_kind(row.get("item_unit"))
        size = _size(row.get("розмір"))
        side = [float(x) for x in size.split("x")] if size else None
        m2 = (
            qty
            if kind == "m2"
            else (qty * side[0] * side[1] / 1e6 if kind == "pcs" and qty and side else None)
        )
        got.append(
            {
                "key": row["key"],
                "dir": row["IM_EX"],
                "type": row.get("тип"),
                "kg": number(row["KOL1"]) or 0.0,
                "usd": number(row["USDF"]) or 0.0,
                "m2": m2,
                "thick": number(row.get("товщина (мм)")),
                "size": size,
                "brand": row.get("Brand"),
            }
        )
    got = pl.DataFrame(got, infer_schema_length=None)
    want = ref.select(
        "key",
        pl.col("Flow").alias("dir"),
        pl.col(PLASTICS_TYPE).alias("type"),
        pl.col("Specific weigh, kg").cast(pl.Float64).alias("kg"),
        pl.col("Cost USDF").cast(pl.Float64).alias("usd"),
        pl.col("Number_of_units").cast(pl.Float64).alias("m2"),
        pl.col("Товщина, мм").cast(pl.Float64, strict=False).alias("thick"),
        pl.col("Ширина, мм").cast(pl.Float64, strict=False).alias("w"),
        pl.col("Довжина, мм").cast(pl.Float64, strict=False).alias("l"),
        pl.col("NS_Brand_name").alias("brand"),
    )

    lines += ["", "Обсяги (спільні ключі вибірки):"]
    common = set(want["key"]) & set(got["key"])
    w = want.filter(pl.col("key").is_in(list(common)))
    g = got.filter(pl.col("key").is_in(list(common)))
    for col, label in (("kg", "кг"), ("usd", "USD")):
        a, b = w[col].sum(), g[col].sum()
        lines.append(f"  {label:4} еталон {a:12.1f}  adn {b:12.1f}  {(b / a - 1) * 100:+.1f} %")
    full = g.group_by("key").agg(pl.col("m2").sum(), pl.col("m2").is_null().any().alias("gap"))
    full = full.filter(~pl.col("gap"))
    ref_m2 = w.filter(pl.col("key").is_in(full["key"].to_list()))["m2"].sum()
    if ref_m2:
        lines.append(
            f"  м²   у {full.height} з {len(common)} ключів, де adn має м² для всіх позицій: "
            f"еталон {ref_m2:.0f}, "
            f"adn {full['m2'].sum():.0f} ({(full['m2'].sum() / ref_m2 - 1) * 100:+.1f} %)"
        )

    # Позиції в межах ключа: та сама товщина й розмір → та сама товщина → за порядком.
    pairs = []
    for key in sorted(common):
        rs = w.filter(pl.col("key") == key).to_dicts()
        gs = g.filter(pl.col("key") == key).to_dicts()
        for r in rs:
            r["size"] = _size(f"{r['w']}x{r['l']}") if r["w"] and r["l"] else None
        free = list(range(len(gs)))
        for rule in ("both", "thick", "any"):
            for r in rs:
                if r.get("_m") is not None:
                    continue
                for i in free:
                    same_t = (
                        r["thick"] is not None
                        and gs[i]["thick"] is not None
                        and abs(r["thick"] - gs[i]["thick"]) < 1e-6
                    )
                    if (rule == "both" and not (same_t and r["size"] == gs[i]["size"])) or (
                        rule == "thick" and not same_t
                    ):
                        continue
                    r["_m"] = i
                    free.remove(i)
                    break
        for r in rs:
            m = gs[r["_m"]] if r.get("_m") is not None else {}
            pairs.append((r, m))
    n = len(pairs)
    ok_type = sum(r["type"] == m.get("type") for r, m in pairs)
    with_t = [(r, m) for r, m in pairs if r["thick"] is not None]
    ok_t = sum(m.get("thick") is not None and abs(r["thick"] - m["thick"]) < 1e-6 for r, m in with_t)
    with_s = [(r, m) for r, m in pairs if r["size"]]
    ok_s = sum(r["size"] == m.get("size") for r, m in with_s)
    with_b = [(r, m) for r, m in pairs if r["brand"]]
    ok_b = sum(_same_brand(r["brand"], m.get("brand")) for r, m in with_b)
    lines += [
        "",
        f"Позиції: еталон {n}, adn {g.height}",
        f"  тип     {ok_type}/{n}  ({ok_type / max(n, 1) * 100:.0f} %)",
        f"  товщина {ok_t}/{len(with_t)}  ({ok_t / max(len(with_t), 1) * 100:.0f} %)",
        f"  розмір  {ok_s}/{len(with_s)}  ({ok_s / max(len(with_s), 1) * 100:.0f} %)",
        f"  бренд   {ok_b}/{len(with_b)}  ({ok_b / max(len(with_b), 1) * 100:.0f} %)",
    ]
    bad = [
        (r, m)
        for r, m in pairs
        if r["type"] != m.get("type")
        or (
            r["thick"] is not None
            and not (m.get("thick") is not None and abs(r["thick"] - m["thick"]) < 1e-6)
        )
    ]
    if bad:
        lines += ["", "Розбіжності (тип / товщина), до 15:"]
        for r, m in bad[:15]:
            lines.append(
                f"  {r['key']}: тип {r['type']} → {m.get('type')}; "
                f"товщина {r['thick']} → {m.get('thick')}; розмір {r['size']} → {m.get('size')}"
            )
    lines += _keys_list("Пропущені ключі", missed) + _keys_list("Зайві ключі", extra)
    return lines


# ── ТІМ ──────────────────────────────────────────────────────────────────────

_DENSITY = "густина (кг/м³)"
_THICK = "товщина (мм)"


def _dims(text) -> list[float] | None:
    if not text or ";" in str(text):
        return None
    found = [float(n.replace(",", ".")) for n in _NUM.findall(str(text))]
    return found if len(found) == 3 else None


def recon_tim(market: Market, sample: Path, adn_path: Path, keys: dict) -> list[str]:
    ref = pl.read_excel(sample / "reference.xlsx")
    ref = ref.with_columns(market.ref_key(ref).alias("key"))
    adn = included(pl.read_excel(adn_path, sheet_name="data"))
    adn = adn.with_columns(market.raw_key(adn).alias("key"))
    lines, missed, extra = filter_quality(keys, set(adn["key"]))
    density = catalog_values(adn_path, _DENSITY)

    rows = []
    for row in adn.iter_rows(named=True):
        kg = number(row["KOL1"]) or 0.0
        qty, kind = number(row.get("item_quantity")), unit_kind(row.get("item_unit"))
        dens = number(row.get(_DENSITY)) or density.get(str(row.get("adn_group") or ""))
        size = _dims(row.get("розміри"))
        thick = number(row.get(_THICK)) or (min(size) if size else None)
        if kind == "m3" and qty:
            m3, src = qty, "м³ з тексту"
        elif kind == "m2" and qty and thick:
            m3, src = qty * thick / 1000, "м² × товщина"
        elif dens:
            m3, src = kg / dens, "кг / густина"
        else:
            m3, src = None, "немає"
        rows.append(
            {
                "key": row["key"],
                "dir": row["IM_EX"],
                "type": row.get("тип"),
                "t": kg / 1000,
                "m3": m3,
                "src": src,
            }
        )
    got = pl.DataFrame(rows, infer_schema_length=None)
    sw = {"SW (BTV/BSTV)": "SW"}
    got = got.with_columns(
        pl.col("type").replace(sw), pl.col("dir").replace({"Імпорт": "Import", "Експорт": "Export"})
    )
    want = ref.select(
        "key",
        pl.col("prod(sales)/ imp/exp").alias("dir"),
        pl.col("Type").replace(sw).alias("type"),
        pl.col("Actual volume, t").cast(pl.Float64).alias("t"),
        (pl.col("Volume, ths.m3").cast(pl.Float64) * 1000).alias("m3"),
    )
    common = set(want["key"]) & set(got["key"])
    w = want.filter(pl.col("key").is_in(list(common)))
    g = got.filter(pl.col("key").is_in(list(common)))
    by = ["dir", "type"]
    table = (
        w.group_by(by)
        .agg(pl.sum("t").alias("t_ref"), pl.sum("m3").alias("m3_ref"))
        .join(
            g.group_by(by).agg(pl.sum("t").alias("t_adn"), pl.col("m3").sum().alias("m3_adn")),
            on=by,
            how="full",
            coalesce=True,
        )
        .sort(by)
    )
    lines += ["", "Обсяги за напрямом і типом (спільні ключі):"]
    for r in table.iter_rows(named=True):
        lines.append(
            f"  {r['dir']:7} {r['type']!s:5}  т {r['t_ref'] or 0:9.1f} → {r['t_adn'] or 0:9.1f}   "
            f"м³ {r['m3_ref'] or 0:9.0f} → {r['m3_adn'] or 0:9.0f}"
        )
    for d in ("Import", "Export"):
        a, b = w.filter(pl.col("dir") == d), g.filter(pl.col("dir") == d)
        if a.height:
            lines.append(
                f"  {d:7} разом т {(b['t'].sum() / a['t'].sum() - 1) * 100:+.1f} %, "
                f"м³ {(b['m3'].sum() / a['m3'].sum() - 1) * 100:+.1f} %"
            )
    src = g.group_by("src").agg(pl.len(), pl.sum("t"), pl.col("m3").sum()).sort("src")
    lines += ["", "Звідки м³ у adn:"] + [
        f"  {r['src']:14} рядків {r['len']:4}  т {r['t']:8.1f}  м³ {r['m3']:9.0f}"
        for r in src.iter_rows(named=True)
    ]

    # Ключ за ключем: тип за тоннажем (ключ «правильний», якщо тоннаж кожного типу збігається ±5 %).
    per = (
        w.group_by("key", "type")
        .agg(pl.sum("t").alias("a"))
        .join(
            g.group_by("key", "type").agg(pl.sum("t").alias("b")),
            on=["key", "type"],
            how="full",
            coalesce=True,
        )
        .with_columns(pl.col("a").fill_null(0), pl.col("b").fill_null(0))
    )
    bad = per.filter((pl.col("a") - pl.col("b")).abs() > 0.05 * pl.max_horizontal("a", "b") + 0.01)
    ok = len(common) - bad["key"].n_unique()
    lines += ["", f"Ключі з тим самим тоннажем кожного типу (±5 %): {ok}/{len(common)}"]
    for r in bad.sort("a", descending=True).head(15).iter_rows(named=True):
        lines.append(f"  {r['key']}: {r['type']} еталон {r['a']:.2f} т, adn {r['b']:.2f} т")
    lines += _keys_list("Пропущені ключі", missed) + _keys_list("Зайві ключі", extra)
    return lines


def _keys_list(title: str, keys: set[str]) -> list[str]:
    if not keys:
        return []
    return ["", f"{title}: {', '.join(sorted(keys)[:20])}" + (" …" if len(keys) > 20 else "")]


RECON = {"plastics": recon_plastics, "tim": recon_tim}
