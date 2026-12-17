"""Звірка результату adn з еталоном на вибірці: лише ключі вибірки, з обох боків однаково.

Метрики, стійкі до малої вибірки: відсів (ключі в / поза ринком), точність характеристик позицій,
обсяги по ключах (абсолютна різниця), а не лише відсоток від суми.
"""

from __future__ import annotations

import os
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
    lines += ["", "Обсяги за типом (кг, USD — за типом кожного боку; м² — по зіставлених позиціях):"]
    lines += _type_table(
        w.group_by("type").agg(pl.sum("kg"), pl.sum("usd")),
        g.group_by("type").agg(pl.sum("kg"), pl.sum("usd")),
        ("kg", "usd"),
    )
    m2_rows = [
        {"type": r["type"], "ref": r["m2"] or 0.0, "adn": m.get("m2") or 0.0, "gap": m.get("m2") is None}
        for r, m in pairs
    ]
    if m2_rows:
        m2 = pl.DataFrame(m2_rows).group_by("type").agg(
            pl.sum("ref"),
            pl.sum("adn"),
            pl.sum("gap"),
            pl.len().alias("n"),
            pl.col("ref").filter(~pl.col("gap")).sum().alias("ref_has"),
        )
        for r in m2.sort("type").iter_rows(named=True):
            lines.append(
                f"  м²  {r['type']!s:36} усе: еталон {r['ref']:9.0f} adn {r['adn']:9.0f} {_pct(r['adn'], r['ref'])} · "
                f"де adn має м² ({r['n'] - r['gap']}/{r['n']} поз.): еталон {r['ref_has']:9.0f} {_pct(r['adn'], r['ref_has'])}"
            )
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
        limit = int(os.environ.get("ADN_RECON_LIMIT", "15"))
        lines += ["", f"Розбіжності (тип / товщина), до {limit}:"]
        for r, m in bad[:limit]:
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


def _pct(b: float | None, a: float | None) -> str:
    a, b = a or 0.0, b or 0.0
    return f"{(b / a - 1) * 100:+7.1f} %" if a else ("      — " if not b else "   нове ")


def _type_table(ref: pl.DataFrame, adn: pl.DataFrame, cols: tuple[str, ...]) -> list[str]:
    """Еталон → adn за типом: кожен бік зі своїм типом (тип adn може відрізнятися від еталонного)."""
    t = ref.join(adn, on="type", how="full", coalesce=True, suffix="_adn").sort("type", nulls_last=True)
    out = []
    for r in t.iter_rows(named=True):
        cells = [
            f"{c} {r[c] or 0:12.1f} → {r[c + '_adn'] or 0:12.1f} {_pct(r[c + '_adn'], r[c])}" for c in cols
        ]
        out.append(f"  {r['type']!s:36} " + " | ".join(cells))
    return out


def _labels_for(market: Market, sample: Path, keys: dict) -> tuple[pl.DataFrame, pl.DataFrame]:
    """ПДВ: результат adn і розмітка рядок у рядок (той самий порядок рядків ключів вибірки)."""
    assert market.read_labels is not None
    chosen = set(keys["in"]) | set(keys["out"])
    labels = market.read_labels()
    labels = labels.filter(market.raw_key(labels).is_in(list(chosen)))
    adn = pl.read_excel(sample / "adn.xlsx", sheet_name="data", infer_schema_length=None)
    if adn.height != labels.height:
        raise SystemExit(f"рядків adn {adn.height} ≠ розмітки {labels.height}")
    text = market.text_column
    same = (adn[text].cast(pl.String) == labels[text].cast(pl.String)).sum()
    if same != adn.height:
        raise SystemExit(f"порядок рядків не збігся: {same}/{adn.height}")
    return adn, labels


def _col(frame: pl.DataFrame, prefix: str) -> str | None:
    """Точна назва, інакше перша колонка з цим початком."""
    if prefix in frame.columns:
        return prefix
    return next((c for c in frame.columns if c.startswith(prefix)), None)


def _num_col(frame: pl.DataFrame, prefix: str) -> pl.Series:
    name = _col(frame, prefix)
    if name is None:
        return pl.Series([None] * frame.height, dtype=pl.Float64)
    return pl.Series([number(v) for v in frame[name].to_list()], dtype=pl.Float64)


def _filter_rows(ref_in: pl.Series, adn_in: pl.Series) -> list[str]:
    both = int((ref_in & adn_in).sum())
    r, a = int(ref_in.sum()), int(adn_in.sum())
    return [
        f"Відсів (рядки): еталон {r}, adn {a}, обидва {both}; "
        f"recall {both / max(r, 1) * 100:.1f} %, precision {both / max(a, 1) * 100:.1f} %"
    ]


def _brand_norm(s) -> str:
    s = re.sub(r"[^0-9a-zа-яіїєґ]", "", str(s or "").casefold())
    return {"фармина": "farmina", "фарміна": "farmina"}.get(s, s)


# ── Корми (ПДВ) ──────────────────────────────────────────────────────────────

_PET_GRN = "Обсяги постачання"
_PET_QTY = "Кількість (об"


def recon_pet(market: Market, sample: Path, adn_path: Path, keys: dict) -> list[str]:
    adn, lab = _labels_for(market, sample, keys)
    inc = adn["include"].cast(pl.String).str.to_lowercase().is_in(["true", "1"])
    qty = _num_col(adn, _PET_QTY)
    weight = _num_col(adn, "вага")
    f = pl.DataFrame(
        {
            "key": market.raw_key(adn),
            "text": adn[market.text_column].cast(pl.String),
            "ref_in": (lab["Type"] == "Корм для тварин").fill_null(False),
            "adn_in": inc,
            "ref_type": lab["Type of feed"].cast(pl.String).str.to_lowercase(),
            "adn_type": adn["тип"].cast(pl.String).str.to_lowercase() if "тип" in adn.columns else None,
            "ref_app": lab["Appointment"].cast(pl.String).replace({"Собаки": "собака", "Коти": "кіт"}),
            "adn_app": adn["призначення"].cast(pl.String) if "призначення" in adn.columns else None,
            "ref_tm": lab["ТМ"].cast(pl.String),
            "adn_tm": adn["TM"].cast(pl.String) if "TM" in adn.columns else None,
            "ref_w": _num_col(lab, "Вага за штуку"),
            "adn_w": weight,
            "grn": _num_col(adn, _PET_GRN),
            "ref_t": _num_col(lab, "Вага, тонн").fill_null(0),
            "adn_t": weight * qty / 1000,
        }
    )
    lines = _filter_rows(f["ref_in"], f["adn_in"])
    ref_in, adn_in = f.filter("ref_in"), f.filter("adn_in")
    ref_g = ref_in.group_by(pl.concat_str("ref_type", "ref_app", separator=" · ").alias("type")).agg(
        (pl.sum("grn") / 1000).alias("тис_грн"), pl.sum("ref_t").alias("т")
    )
    adn_g = adn_in.group_by(pl.concat_str("adn_type", "adn_app", separator=" · ").alias("type")).agg(
        (pl.sum("grn") / 1000).alias("тис_грн"), pl.col("adn_t").fill_null(0).sum().alias("т")
    )
    lines += ["", "Обсяги за типом корму × призначенням (тис. грн, т):"]
    lines += _type_table(ref_g, adn_g, ("тис_грн", "т"))
    lines.append(
        f"  {'РАЗОМ':36} тис_грн {ref_in['grn'].sum() / 1000:12.1f} → {adn_in['grn'].sum() / 1000:12.1f} "
        f"{_pct(adn_in['grn'].sum(), ref_in['grn'].sum())} | т {ref_in['ref_t'].sum():12.1f} → "
        f"{adn_in['adn_t'].fill_null(0).sum():12.1f} {_pct(adn_in['adn_t'].fill_null(0).sum(), ref_in['ref_t'].sum())}"
    )
    lines.append(f"  рядків adn у ринку без ваги: {adn_in['adn_w'].is_null().sum()}")
    both = f.filter(pl.col("ref_in") & pl.col("adn_in"))
    n = max(both.height, 1)
    ok = {
        "тип": int((both["ref_type"] == both["adn_type"]).fill_null(False).sum()),
        "призначення": sum(
            bool(a) and a in str(b or "").split(", ") and (b or "").count(",") == 0
            for a, b in zip(both["ref_app"], both["adn_app"], strict=True)
        ),
        "TM": sum(
            bool(_brand_norm(a)) and _brand_norm(a) == _brand_norm(b)
            for a, b in zip(both["ref_tm"], both["adn_tm"], strict=True)
        ),
        "вага": int(((both["ref_w"] - both["adn_w"]).abs() < 1e-6).fill_null(False).sum()),
    }
    lines += ["", f"Поля на спільних рядках ({both.height}):"]
    lines += [f"  {k:12} {v}/{both.height}  ({v / n * 100:.1f} %)" for k, v in ok.items()]
    return lines + _pdv_diffs(f)


def _pdv_diffs(f: pl.DataFrame) -> list[str]:
    top = lambda frame: frame.group_by("text").len().sort("len", descending=True).head(12)  # noqa: E731
    lines = ["", "Пропущені рядки (еталон так, adn ні):"]
    lines += [f"  {n:5} {t[:120]}" for t, n in top(f.filter(pl.col("ref_in") & ~pl.col("adn_in"))).iter_rows()]
    lines += ["", "Зайві рядки (adn так, еталон ні):"]
    lines += [f"  {n:5} {t[:120]}" for t, n in top(f.filter(~pl.col("ref_in") & pl.col("adn_in"))).iter_rows()]
    return lines


# ── Гнутий профіль (ПДВ) ─────────────────────────────────────────────────────

STEEL = 7850.0  # кг/м³, як у формулі еталону


def _section_mm(text) -> list[float] | None:
    found = [float(n.replace(",", ".")) for n in _NUM.findall(str(text or ""))]
    return found or None


def _kg_per_m(dims_mm: list[float] | None, t_mm: float | None) -> float | None:
    """Площа перерізу як у еталоні: (Σ полиць − (k−1)·t)·t; k — кількість полиць."""
    if not dims_mm or not t_mm:
        return None
    t = t_mm / 1000
    dims = [d / 1000 for d in dims_mm if d]
    return (sum(dims) - (len(dims) - 1) * t) * t * STEEL


_SECTION = re.compile(r"\d+(?:[.,]\d+)?(?:\s*[хxХX×/]\s*\d+(?:[.,]\d+)?)+")


def _section_ok(ref, adn, text) -> bool:
    """Переріз adn правильний, якщо збігається з еталоном з урахуванням повторів (20х20х40х20х20 ≠ 20х20х40).
    Виняток — умовність еталону: він розгортає симетричні полиці (С 100х50х14 → 100, 50, 50, 14, 14);
    тоді adn правильний, якщо дав рівно запис перерізу з тексту і множина розмірів та сама."""
    if not ref or not adn:
        return False
    r, a = sorted(round(v, 3) for v in ref), sorted(round(v, 3) for v in adn)
    if r == a:
        return True
    chunks = [[float(n.replace(",", ".")) for n in _NUM.findall(c)] for c in _SECTION.findall(str(text or ""))]
    in_text = max(chunks, key=len) if chunks else []
    return set(r) == set(a) and sorted(round(v, 3) for v in in_text) == a


def recon_bent(market: Market, sample: Path, adn_path: Path, keys: dict) -> list[str]:
    adn, lab = _labels_for(market, sample, keys)
    inc = adn["include"].cast(pl.String).str.to_lowercase().is_in(["true", "1"])
    unit = adn["Одиниця виміру товару/ послуги"].cast(pl.String).str.to_lowercase()
    qty = _num_col(adn, _PET_QTY)
    t_adn = _num_col(adn, "товщина")
    len_adn = _num_col(adn, "довжина")
    sec_adn = [
        _section_mm(v) for v in (adn["переріз"].to_list() if "переріз" in adn.columns else [None] * adn.height)
    ]
    rm_adn = [
        q if u in ("м", "пог.м") else (q * ln if u == "шт" and q is not None and ln is not None else None)
        for u, q, ln in zip(unit.to_list(), qty.to_list(), len_adn.to_list(), strict=True)
    ]
    kgm_adn = [_kg_per_m(s, t) for s, t in zip(sec_adn, t_adn.to_list(), strict=True)]
    ref_dims = [
        [d * 1000 for d in row if d] if row[0] is not None else None
        for row in lab.select([f"d{i}, m" for i in range(1, 6)]).cast(pl.Float64).iter_rows()
    ]
    f = pl.DataFrame(
        {
            "key": market.raw_key(adn),
            "text": adn[market.text_column].cast(pl.String),
            "ref_in": (lab["Type"] == "Профіль").fill_null(False),
            "adn_in": inc,
            "ref_type": lab["Shape"].cast(pl.String).str.to_lowercase(),
            "adn_type": adn["тип"].cast(pl.String).str.to_lowercase() if "тип" in adn.columns else None,
            "ref_t": _num_col(lab, "Thickness, m") * 1000,
            "adn_t": t_adn,
            "ref_len": _num_col(lab, "Length, m"),
            "adn_len": len_adn,
            "ref_sec": [sorted(d) if d else None for d in ref_dims],
            "adn_sec": [sorted(d) if d else None for d in sec_adn],
            "grn": _num_col(adn, _PET_GRN),
            "ref_rm": _num_col(lab, "Length, r.m"),
            "adn_rm": pl.Series(rm_adn, dtype=pl.Float64),
            "ref_tn": _num_col(lab, "Weight, kg") / 1000,
            "adn_tn": pl.Series(
                [k * r / 1000 if k is not None and r is not None else None for k, r in zip(kgm_adn, rm_adn, strict=True)],
                dtype=pl.Float64,
            ),
        },
        strict=False,
    )
    lines = _filter_rows(f["ref_in"], f["adn_in"])
    ref_in, adn_in = f.filter("ref_in"), f.filter("adn_in")
    agg = lambda side: [  # noqa: E731
        pl.len().cast(pl.Float64).alias("рядків"),
        (pl.sum("grn") / 1000).alias("тис_грн"),
        pl.col(f"{side}_rm").fill_null(0).sum().alias("м_п"),
        pl.col(f"{side}_tn").fill_null(0).sum().alias("т"),
    ]
    ref_g = ref_in.group_by(pl.col("ref_type").alias("type")).agg(agg("ref"))
    adn_g = adn_in.group_by(pl.col("adn_type").alias("type")).agg(agg("adn"))
    lines += ["", "Обсяги за формою (рядків, тис. грн, м.п., т; т adn — з товщини й перерізу adn):"]
    lines += _type_table(ref_g, adn_g, ("рядків", "тис_грн", "м_п", "т"))
    tot = lambda frame, side: (  # noqa: E731
        frame.height, frame["grn"].sum() / 1000, frame[f"{side}_rm"].fill_null(0).sum(), frame[f"{side}_tn"].fill_null(0).sum()
    )
    a, b = tot(ref_in, "ref"), tot(adn_in, "adn")
    lines.append(
        f"  {'РАЗОМ':36} " + " | ".join(
            f"{n} {x:12.1f} → {y:12.1f} {_pct(y, x)}" for n, x, y in zip(("рядків", "тис_грн", "м_п", "т"), a, b, strict=True)
        )
    )
    lines.append(f"  рядків adn у ринку без м.п.: {adn_in['adn_rm'].is_null().sum()}, без т: {adn_in['adn_tn'].is_null().sum()}")
    has = f.filter(pl.col("ref_in") & pl.col("adn_in") & pl.col("adn_tn").is_not_null())
    for shape, part in sorted(has.group_by("ref_type"), key=lambda kv: str(kv[0])):
        lines.append(
            f"  т лише там, де adn має переріз · {shape[0]!s:6} рядків {part.height:3}: "
            f"еталон {part['ref_tn'].sum():8.2f} → adn {part['adn_tn'].sum():8.2f} {_pct(part['adn_tn'].sum(), part['ref_tn'].sum())}"
        )
    both = f.filter(pl.col("ref_in") & pl.col("adn_in"))
    n = max(both.height, 1)
    close = lambda x, y: x is not None and y is not None and abs(x - y) < 1e-6  # noqa: E731
    ok = {
        "форма": int((both["ref_type"] == both["adn_type"]).fill_null(False).sum()),
        "товщина": sum(close(x, y) for x, y in zip(both["ref_t"], both["adn_t"], strict=True)),
        "переріз": sum(
            _section_ok(x, y, t)
            for x, y, t in zip(both["ref_sec"].to_list(), both["adn_sec"].to_list(), both["text"].to_list(), strict=True)
        ),
        "довжина": sum(close(x, y) for x, y in zip(both["ref_len"], both["adn_len"], strict=True)),
        "м.п.": sum(close(x, y) for x, y in zip(both["ref_rm"], both["adn_rm"], strict=True)),
    }
    lines += ["", f"Поля на спільних рядках ({both.height}):"]
    lines += [f"  {k:10} {v}/{both.height}  ({v / n * 100:.1f} %)" for k, v in ok.items()]
    return lines + _pdv_diffs(f)


def _keys_list(title: str, keys: set[str]) -> list[str]:
    if not keys:
        return []
    return ["", f"{title}: {', '.join(sorted(keys)[:20])}" + (" …" if len(keys) > 20 else "")]


RECON = {"plastics": recon_plastics, "tim": recon_tim, "pet": recon_pet, "bent": recon_bent}
