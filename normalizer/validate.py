"""Крок 5 — валідація, впевненість і формування черги на перегляд."""


def validate_row(row, match_kind, match_score, project):
    v = project.validators
    conf_map = v.get("confidence", {})
    flags = list(row.pop("_flags_extra", []))

    if match_kind == "exact_alias":
        conf = conf_map.get("exact_alias", 1.0)
    elif match_kind == "contextual_alias":
        conf = conf_map.get("contextual_alias", 0.9)
        flags.append("brand_from_trademark")
    elif match_kind == "fuzzy_alias":
        conf = conf_map.get("fuzzy_alias", 0.75) * float(match_score or 1.0)
        flags.append("fuzzy_subbrand")
    elif match_kind == "llm":
        conf = conf_map.get("llm", 0.6)
        flags.append("llm_resolved")
    else:
        conf = conf_map.get("unresolved", 0.0)
        flags.append("subbrand_not_resolved")

    if row.get("_pn_source") == "learned_format":
        # товщина з опису підставлена у вивчений формат назви — це норма, не сумнів
        flags.append("new_thickness")
    elif row.get("_pn_source") == "template":
        conf = min(conf, conf_map.get("learned_product_name", 0.95))
        flags.append("product_name_from_template")
    elif row.get("_pn_source") == "subbrand_only":
        conf = min(conf, 0.5)
        flags.append("no_thickness")

    for field, (lo, hi) in (v.get("ranges") or {}).items():
        val = row.get(field)
        if val is not None and not (lo <= float(val) <= hi):
            flags.append(f"out_of_range:{field}")
            conf = min(conf, 0.4)

    for field in v.get("required", []):
        if not row.get(field):
            flags.append(f"missing:{field}")
            conf = min(conf, 0.3)

    confirmed = row.pop("_confirmed", None)
    if confirmed == "match":
        # Аналітик підтвердив, що для цього патерну суббренд визначається правильно.
        # Знімаємо сумніви щодо ІДЕНТИФІКАЦІЇ, але не перевірки самого рядка:
        # вийшла за діапазон товщина — це факт цього рядка, а не патерну.
        hard = [f for f in flags if f.startswith(("out_of_range:", "missing:"))
                or f in ("density_mismatch", "subbrand_not_resolved")]
        if hard:
            flags = hard + ["confirmed_pattern"]
            conf = min(conf, 0.5)
        else:
            conf = 1.0
            flags = ["confirmed"]
    elif confirmed == "changed":
        # патерн підтверджували, але словник відтоді змінився і результат інший —
        # мовчки приймати не можна, це якраз той випадок, коли треба подивитись
        flags.append("confirmed_but_result_changed")
        conf = min(conf, 0.5)

    row["_confidence"] = round(conf, 3)
    row["_flags"] = ",".join(flags)
    row["_needs_review"] = conf < v.get("review_threshold", 0.8)
    return row
