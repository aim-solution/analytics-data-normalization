"""Оркестрація конвеєра.

Порядок фаз свідомо такий: спершу ДЕШЕВЕ по всіх рядках, потім ДОРОГЕ по тому,
що лишилось, і дороге працює з патернами, а не з рядками.
"""
import collections, csv, os, time

from . import ingest, resolve as R, segment, validate as V
from .ingest import carry_columns
from .config import Project
from .dedupe import PatternCache
from .extract_llm import get as get_llm
from .extract_rules import (SubbrandMatcher, brand_of_declaration, contextual_match,
                            density, dimensions, pack_weight_kg, section_fields,
                            text_fields)
from .learn import LearningLoop, LlmCancelled
from .output import (build_preview, collapse_review, write, write_latest_pointer,
                     write_preview_sidecar)
from .prefilter import Prefilter
from .progress import Reporter


def _write_learned_rules(project_path, rules):
    """Правила, вивчені LLM, лишаються окремим файлом — щоб їх можна було
    переглянути і відкликати, не чіпаючи ручний і намайнений словники."""
    if not rules:
        return
    path = os.path.join(project_path, "dict", "aliases_llm.csv")
    known = set()
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            known = {r["alias"] for r in csv.DictReader(f) if r.get("alias")}
    new = [c for c in rules if c.alias not in known]
    if not new:
        return
    exists = os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(["alias", "subbrand", "support", "confidence", "sample"])
        for c in new:
            w.writerow([c.alias, c.subbrand, c.support, round(c.confidence, 2), c.sample[:200]])


def _load_known_non_products(project_path, taxonomy_fingerprint):
    """Патерни, про які минулого разу з'ясували: це не товар цього ринку.

    Прив'язані до відбитка таксономії: щойно в неї додали суббренди, питання
    ставиться заново — раптом тепер відповідник з'явився."""
    path = os.path.join(project_path, "dict", "known_non_products.csv")
    if not os.path.exists(path):
        return frozenset(), []
    with open(path, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    live = {r["pattern"] for r in rows
            if r.get("taxonomy_fingerprint") == taxonomy_fingerprint}
    return frozenset(live), rows


def _write_known_non_products(project_path, previous, entities, taxonomy_fingerprint):
    path = os.path.join(project_path, "dict", "known_non_products.csv")
    by_pattern = {r["pattern"]: r for r in previous}
    for e in entities:
        if not e.get("pattern"):
            continue
        by_pattern[e["pattern"]] = {
            "pattern": e["pattern"],
            "proposed_name": e.get("proposed") or e.get("alias") or "",
            "positions": e.get("cluster_size", 0),
            "taxonomy_fingerprint": taxonomy_fingerprint,
            "sample": e.get("sample", "")[:200],
        }
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, ["pattern", "proposed_name", "positions",
                               "taxonomy_fingerprint", "sample"])
        w.writeheader()
        w.writerows(by_pattern.values())


def _extend_product_index(project_path, learned):
    """Нові пари (суббренд, товщина) дописуються в каталог.

    Товщину беремо з опису, формат назви — зі словника. Наступного місяця така
    сама позиція піде як звичайне влучання, без жодних прапорців. Саме це знімає
    потребу «перевіряти все-все» на новому ринку."""
    if not learned:
        return 0
    path = os.path.join(project_path, "dict", "product_index_learned.csv")
    known = set()
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            known = {(r["subbrand"], r["thickness"]) for r in csv.DictReader(f)}
    new = {}
    for sb, th, pn in learned:
        key = (sb, str(int(th)))
        if key in known or key in new:
            continue
        new[key] = pn
    if not new:
        return 0
    exists = os.path.exists(path) and os.path.getsize(path) > 0
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(["subbrand", "thickness", "product_name", "source"])
        for (sb, th), pn in sorted(new.items()):
            w.writerow([sb, th, pn, "learned_format"])
    return len(new)


def _write_new_entities(project_path, entities):
    """Черга нових сутностей: LLM каже «жоден суббренд не підходить».

    Це не сміття — це або справді новий продукт на ринку, або промах префільтра.
    І те, й те вимагає рішення людини, тому складається окремим файлом."""
    if not entities:
        return
    agg = {}
    for e in entities:
        key = (e["proposed"] or e["alias"] or e["sample"][:60]).strip()
        cur = agg.setdefault(key, {"proposed": e["proposed"], "positions": 0,
                                   "sample": e["sample"]})
        cur["positions"] += e["cluster_size"]
    path = os.path.join(project_path, "dict", "new_entities_proposed.csv")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["proposed_name", "positions", "sample", "decision"])
        for k, v in sorted(agg.items(), key=lambda kv: -kv[1]["positions"]):
            w.writerow([k, v["positions"], v["sample"], ""])


def _apply_delivery(row, rec, fragment, rules):
    """Колонки здачі з номенклатури. Жовті клітинки джерела не читаються."""
    delivery = rules.get("delivery") or {}
    if not delivery and not rules.get("from_description") and not rules.get("section"):
        return
    row.update(text_fields(fragment, rules))
    row.update(section_fields(fragment, rules))
    for out_name, src_key in (delivery.get("copy") or {}).items():
        if src_key == "description":
            row[out_name] = str(rec.get("description") or "")
        elif src_key in row and row.get(src_key) not in (None, ""):
            # не затираємо вже заповнене (напр. Form type зі словника)
            if row.get(out_name) in (None, ""):
                row[out_name] = row.get(src_key)
        else:
            row[out_name] = rec.get(src_key)
    weight_cfg = delivery.get("pack_weight") or {}
    piece = pack_weight_kg(fragment, rules)
    piece_col = weight_cfg.get("column")
    if piece_col and piece is not None:
        row[piece_col] = piece
    raw_qty = rec.get(weight_cfg.get("quantity_field") or "")
    try:
        qty = (None if raw_qty in (None, "")
               else float(str(raw_qty).replace(",", ".").replace(" ", "")))
    except ValueError:
        qty = None
    if weight_cfg.get("quantity_column") and qty is not None:
        row[weight_cfg["quantity_column"]] = qty
    if piece is None or qty is None:
        return
    total = piece * qty
    if weight_cfg.get("total_kg"):
        row[weight_cfg["total_kg"]] = round(total, 4)
    if weight_cfg.get("total_t"):
        row[weight_cfg["total_t"]] = round(total / 1000, 6)


def run(project_path, input_path, output_path, llm_provider="none", use_cache=True,
        progress=None, write_normalized=False, confirm_llm=None,
        llm_max_input_tokens=None):
    t0 = time.time()
    report = Reporter(progress)
    p = Project(project_path)
    segment.configure(p.parse)

    # ── фаза 0-1: прийом і префільтр ───────────────────────────────────────
    report.phase("Читання файла")
    rows = ingest.read_rows(input_path, p.source)
    report.phase("Префільтр", total=len(rows))
    kept, dropped = Prefilter(p.filters).apply(rows)

    matcher = SubbrandMatcher(p.aliases)
    cache = PatternCache(os.path.join(project_path, "cache", "patterns.json"),
                         fingerprint=p.fingerprint) if use_cache else None
    first_run = not (cache and cache.data)

    # ── фаза 2: сегментація ────────────────────────────────────────────────
    stats = collections.Counter()
    items = []
    is_product = lambda f: bool(matcher.match(f)[0])          # noqa: E731
    report.phase("Сегментація", total=len(kept))
    for i, rec in enumerate(kept, start=1):
        report.step("Сегментація", i, len(kept))
        text = str(rec.get("description") or "")
        foot = segment.footer(text)
        frags = segment.items(text, is_product=is_product)
        if not frags:
            stats["descriptions_without_items"] += 1
            frags = [text[:300]]        # не втрачаємо рядок — піде в чергу на перегляд
        brand = brand_of_declaration(rec, foot, p)
        for i, fr in enumerate(frags):
            items.append({"rec": rec, "foot": foot, "index": i, "fragment": fr,
                          "brand": brand})

    # ── фаза 3: трек А по всіх позиціях ────────────────────────────────────
    from .textnorm import key_exact
    report.phase("Словник", total=len(items))
    for i, it in enumerate(items, start=1):
        report.step("Словник", i, len(items))
        fr = it["fragment"]
        exact = p.patterns.get(key_exact(fr))
        if exact:                     # рішення аналітика за цим патерном — без питань
            it.update(subbrand=exact["subbrand"], kind="exact_alias", score=1.0)
            stats["track_a_manual_pattern"] += 1
            continue
        cached = cache.get(fr) if cache else None
        if cached is not None:
            sb = cached.get("subbrand") or None
            kind, score = cached.get("kind"), cached.get("score") or 0.0
        else:
            sb, kind, score = matcher.match(fr)
            if not sb:
                # бренд декларації відомий із ТМ/виробника — пробуємо «Марка X»
                sb = contextual_match(fr, it.get("brand"), p)
                if sb:
                    kind, score = "contextual_alias", 0.9
            if cache:
                cache.put(fr, {"subbrand": sb or "", "kind": kind, "score": score})
        it.update(subbrand=sb, kind=kind, score=score)
        stats[f"track_a_{kind}" if sb else "residual"] += 1

    # ── фаза 4: цикл навчання на залишку ───────────────────────────────────
    residual = [it["fragment"] for it in items if not it["subbrand"]]
    resolved_pairs = [(it["fragment"], it["subbrand"]) for it in items if it["subbrand"]]
    llm_error, loop = None, None
    if residual:
        try:
            llm = get_llm(llm_provider)
        except RuntimeError as e:
            from .extract_llm import NoopLLM
            llm, llm_error = NoopLLM(), str(e)
        if llm.name != "none":
            report.phase("Навчання LLM")
            known, known_rows = _load_known_non_products(project_path, p.taxonomy_fingerprint)
            loop = LearningLoop(p, matcher, llm,
                                corpus=[it["fragment"] for it in items],
                                confirm=confirm_llm,
                                input_token_limit=llm_max_input_tokens)
            loop.known_non_products = known
            try:
                learned = loop.run(residual, resolved_pairs)
            except LlmCancelled:
                raise
            except Exception as e:                       # noqa: BLE001
                llm_error, learned = str(e), {}
            for it in items:
                if not it["subbrand"] and it["fragment"] in learned:
                    it.update(subbrand=learned[it["fragment"]], kind="llm", score=0.7)
                    stats["track_b"] += 1
                    if cache:
                        cache.put(it["fragment"],
                                  {"subbrand": it["subbrand"], "kind": "llm", "score": 0.7})
            _write_learned_rules(project_path, loop.accepted)
            _write_new_entities(project_path, loop.new_entities)
            _write_known_non_products(project_path, known_rows, loop.new_entities,
                                      p.taxonomy_fingerprint)

    # ── фаза 5-6: резолюція, густина на рівні декларації ────────────────────
    normalized = []
    learned_names = []
    report.phase("Резолюція", total=len(items))
    for i, it in enumerate(items, start=1):
        report.step("Резолюція", i, len(items))
        rec, fr = it["rec"], it["fragment"]
        dims = dimensions(fr, p.rules)
        qty, unit = segment.quantity(fr)
        dd = density(fr, str(rec.get("description") or ""))
        row = R.resolve(rec, it["foot"], it["subbrand"] or "", dims, qty, unit, dd, p)
        _apply_delivery(row, rec, fr, p.rules)
        parsed = set(p.schema.get("columns") or [])
        for name in carry_columns(p.source):
            if name not in parsed:
                row[name] = rec.get(name)
        row.update({"_row_uid": rec["_row_uid"], "_source_file": rec["_source_file"],
                    "_source_row": rec["_source_row"], "_item_index": it["index"],
                    "_item_text": fr[:2000],
                    "_source_description": str(rec.get("description") or "")[:32000],
                    "_track": {"llm": "B"}.get(it["kind"], "A" if it["subbrand"] else "unresolved")})
        row["_match_kind"], row["_match_score"] = it["kind"], it["score"]
        conf = p.confirmed.get(key_exact(fr))
        if conf:
            same = str(row.get("Subbrand") or "").strip() == conf.get("subbrand", "").strip()
            row["_confirmed"] = "match" if same else "changed"
        if row.pop("_pn_source", None) == "learned_format" and row.get("Subbrand"):
            learned_names.append((row["Subbrand"], row["Thickness, mm"], row["Product name"]))
        if not row.get("Brand") and rec.get("_hint_Brand"):
            row["Brand"] = rec.get("_hint_Brand")
        if not row.get("Type") and rec.get("_hint_Type"):
            row["Type"] = rec.get("_hint_Type")
        if not row.get("Form type") and rec.get("_hint_Form type"):
            row["Form type"] = rec.get("_hint_Form type")
        normalized.append(row)

    # ── фаза 7: валідація і вивід ──────────────────────────────────────────
    _extend_product_index(project_path, learned_names)
    for row in normalized:
        V.validate_row(row, row.pop("_match_kind", None), row.pop("_match_score", None), p)
        row.pop("_pn_source", None)
    review_positions = [r for r in normalized if r.pop("_needs_review", False)]
    review = collapse_review(review_positions)
    if cache:
        cache.save()

    track_a = sum(v for k, v in stats.items() if k.startswith("track_a_"))
    n_out = len(normalized)
    leftover = max(n_out - track_a, 0)
    share_a = track_a / n_out if n_out else 0
    summary = {
        "Проєкт": p.name,
        "Вхідний файл": os.path.basename(input_path),
        "Простими словами": (
            f"словник упізнав {track_a} з {n_out} рядків ({share_a:.1%}); "
            f"решта {leftover} — аркуш review_queue"
        ),
        "Сирих рядків": len(rows),
        "Пройшли префільтр": len(kept),
        "Відсіяно префільтром": len(dropped),
        "Позицій на виході (рядок = позиція)": n_out,
        "Закрито треком А (словник+правила)": track_a,
        "Закрито треком Б (LLM)": stats["track_b"],
        "Не розпізнано": stats["residual"] - stats["track_b"],
        "У черзі на перегляд": len(review_positions),
        "Унікальних формулювань у черзі": len(review),
        "Частка на перегляд": f"{len(review_positions)/max(n_out,1):.1%}",
        "Перший прогін профілю": "так" if first_run else "ні",
        "Попадань у кеш патернів": cache.hits if cache else 0,
        "Унікальних патернів у кеші": len(cache.data) if cache else 0,
        "LLM-провайдер": llm_provider if not llm_error else f"{llm_provider} (недоступний)",
    }
    if loop:
        summary.update(loop.summary())
        if stats["residual"]:
            summary["Викликів LLM на 100 нерозпізнаних позицій"] = round(
                loop.llm_calls / stats["residual"] * 100, 1)
    if llm_error:
        summary["УВАГА: трек Б не відпрацював"] = llm_error[:200]
    summary["Час виконання, с"] = round(time.time() - t0, 1)

    preview = build_preview(normalized, review)
    summary["Унікальних лінійок"] = preview["n_subbrands"]
    summary["_top_subbrands"] = preview["top_subbrands"][:12]
    summary["_top_unmatched"] = [
        (r.get("_occurrences"), (r.get("_item_text") or "")[:120])
        for r in preview["unmatched"][:12]
    ]
    omit_normalized = (not write_normalized) or (first_run and track_a == 0)
    if first_run and track_a == 0:
        summary["Аркуш normalized"] = "пропущено: порожній словник — спочатку labeling_queue"
        summary["Де всі рядки з лінійкою"] = "ще немає — спочатку розмітка labeling_queue"
    elif omit_normalized:
        summary["Аркуш normalized"] = "робочий файл — для здачі adn run --full"
        summary["Де всі рядки з лінійкою"] = (
            "немає в цьому файлі. Повний рядок-у-рядок: adn run --full (~70 МБ)"
        )
    else:
        summary["Де всі рядки з лінійкою"] = "аркуш normalized у цьому файлі (один рядок = позиція)"
    report.phase("Запис xlsx")
    write(output_path, p.schema, normalized, review, dropped, summary,
          omit_normalized=omit_normalized, preview=preview,
          carry_columns=carry_columns(p.source))
    # Здача (--full) самодостатня: preview усередині книги. Sidecar — лише робочий прогін.
    if omit_normalized:
        sidecar = write_preview_sidecar(output_path, summary, preview)
        summary["Файл перегляду"] = sidecar.name
        write_latest_pointer(output_path, summary, preview_path=str(sidecar))
    else:
        write_latest_pointer(output_path, summary, delivery=True)
    return summary
