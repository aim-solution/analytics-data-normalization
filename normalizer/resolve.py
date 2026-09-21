"""Крок 4 — резолюція та бізнес-правила: суббренд -> повна таксономія,
канонічна назва продукту, країна за напрямком, одиниці та об'єми."""
import re


def country(record, foot, rules):
    mode = (rules.get("country_field") or {}).get(record.get("direction"), "producer")
    codes = rules.get("country_codes", {})
    names = rules.get("country_names_uk", {})
    if mode == "destination":
        v = record.get("partner_country")
        return names.get(str(v).strip(), str(v).strip() if v else "")
    if foot.get("country_code"):
        return codes.get(foot["country_code"], foot["country_code"])
    if foot.get("country_name"):
        return names.get(foot["country_name"].strip(), foot["country_name"].strip())
    v = record.get("origin_country")
    return names.get(str(v).strip(), str(v).strip() if v else "")


_TRAIL_NUM = re.compile(r"(\d+)(\D*)$")


def _rename_with(example_name, example_thickness, thickness):
    """Підставляє нову товщину у ВИВЧЕНИЙ формат назви цього суббренда.

    'NatuRoll M 050' (50) + 75  -> 'NatuRoll M 075'   (нулі спереду збережено)
    'IZOVAT 100-102' (102) + 106 -> 'IZOVAT 100-106'
    'Penoplex General 150 30' (30) + 40 -> 'Penoplex General 150 40'

    Формат — знання зі словника; саме число — те, що написано в описі. Підганяти
    товщину під каталог не можна: 106 мм в описі означає 106 мм.
    """
    m = _TRAIL_NUM.search(example_name)
    if not m or int(m.group(1)) != int(example_thickness):
        return None
    digits, tail = m.group(1), m.group(2)
    new = str(int(thickness)).zfill(len(digits)) if digits.startswith("0") else str(int(thickness))
    return example_name[:m.start(1)] + new + tail


def product_name(subbrand, thickness, project):
    """Канонічна назва. Товщина завжди з опису; зі словника береться лише формат."""
    if thickness is None:
        return subbrand, "subbrand_only"
    th = int(thickness)
    pn = project.product_index.get((subbrand, th))
    if pn:
        return pn, "learned_product_name"
    known = [t for (sb, t) in project.product_index if sb == subbrand]
    if known:
        near = min(known, key=lambda t: abs(t - th))
        out = _rename_with(project.product_index[(subbrand, near)], near, th)
        if out:
            return out, "learned_format"
    tpl = (project.rules.get("product_name") or {}).get("template", "{subbrand} {thickness:03d}")
    return tpl.format(subbrand=subbrand, thickness=th), "template"


def resolve(record, foot, subbrand, dims, qty, unit, declared_density, project):
    tax = project.taxonomy.get(subbrand, {})
    th = dims["thickness"] if dims else None
    pn, pn_src = product_name(subbrand, th, project) if subbrand else ("", "unresolved")
    return {
        "KD": record.get("company_code"),
        "UA Company": record.get("company"),
        "Foreign partner": record.get("partner"),
        "Date": record.get("date"),
        "Month": record.get("month"),
        "Year": record.get("year"),
        "prod(sales)/ imp/exp": record.get("direction"),
        "HS Code": record.get("hs_code_n"),
        "Type": tax.get("type", ""),
        "Country of Producer/ Destination": country(record, foot, project.rules),
        "Producer holding": tax.get("holding", ""),
        "Brand group": tax.get("brand_group", ""),
        "Brand": tax.get("brand", ""),
        "Subbrand": subbrand or "",
        "Form type": tax.get("form_type", ""),
        "Product name": pn,
        "Thickness, mm": th,
        "Width, mm": dims["width"] if dims else None,
        "Length, mm": (dims["length"] * dims.get("length_mult", 1)) if dims else None,
        "Quantity": qty,
        "Quantity unit": unit,
        "Declared density, kg/m3": declared_density,
        "_pn_source": pn_src,
    }
