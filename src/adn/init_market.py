"""Ініціалізація ринку (market.yaml) з еталонного або сирого файлу."""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adn.group import TextStat, add_text, build_clusters, fold
from adn.market import KNOWN_KINDS, MEASURE_KINDS, MarketError
from adn.source import ResolvedSource, detect_source_kind, resolve_source
from adn.sync_yaml import _norm_phonetic, _translit_to_lat, _words, extract_alias
from adn.value_keywords import ValueKeywordResult, induce_value_keywords

INIT_PROMPT = """Ти допомагаєш ініціалізувати конфігурацію ринку для нормалізації товарних описів.
Тобі надано назву аркуша, список заголовків колонок та зразок кількох рядків таблиці.

Таблиця містить:
1. Сирі технічні колонки первинного документа (митна декларація або податкова накладна: контрагенти, ІПН, реєстраційні номери, дати, ставки ПДВ, суми, вартості, загальна вага партії, технічні коди).
2. Еталонні колонки аналітика (розмітка цільових ознак товару: категорія, підвид, бренд/ТМ, фізичні параметри однієї штуки на кшталт ваги чи товщини).

Твоє завдання — повернути JSON такої структури:
{{
  "title": "Коротка назва ринку або товарної групи українською",
  "description": "Точна назва колонки опису/номенклатури",
  "hs_code": "Точна назва колонки коду УКТЗЕД/TNVED (або null, якщо немає)",
  "keep": ["Список сирих технічних/бухгалтерських колонок документа, які треба зберегти в результат без змін"],
  "fields": [
    {{
      "name": "Точна назва еталонної колонки аналітика (або 'section' / 'dims' для складених геометрій)",
      "kind": "brand | values | text | weight_kg | dims | section | thickness_mm | length_m | quantity"
    }}
  ]
}}

КРИТИЧНІ ПРАВИЛА:
- У "fields" мають потрапити ТІЛЬКИ колонки нормалізації товару (ТМ, бренд, вид, тип, призначення, вага за штуку, геометричні параметри).
- У "fields" НЕ ПОВИННІ потрапляти технічні реквізити документа (області, райони, ІПН продавця/покупця, реєстраційні номери, дати реєстрації, ставки податків, суми ПДВ, загальна вартість або вага партії) — вони мають іти в "keep".

Правила визначення kind для полів аналітика:
- "brand": колонка торгової марки / виробника (ТМ, Бренд, Brand, Subbrand, Виробник).
- "values": категоріальна ознака з обмеженим набором значень (Type, Вид, Призначення, Сегмент).
- "weight_kg": вага чи маса однієї штуки (Вага за штуку кг).
- "thickness_mm": товщина в мм.
- "length_m": лінійна довжина виробу в метрах (не плутати з поличками чи товщиною перерізу).
- "dims": тривимірні габарити (товщина, ширина, довжина через х).
- "section": вироби зі складеним перерізом або координатною серією поличок (d1..d5 або Shape/Thickness). Якщо в таблиці є група координатних слотів d1..d5 або Shape, використовуй одне поле kind: "section".
- "quantity": фасовка або кількість в упаковці.
- "text": інший вільний текст аналітика.

Поверни виключно валідний JSON. Без коментарів і без markdown backticks.

Аркуш: {sheet}
Заголовки:
{headers}

Зразок рядків:
{sample}
"""

RAW_SCOPE_PROMPT = """Ти допомагаєш визначити межу ринку (scope) для товарних описів.
Користувач надав фокус цільового ринку: "{prompt}".
Ось зразок товарних описів з документів:

{descriptions}

Твоє завдання:
1. "title": коротка зрозуміла назва цього ринку українською мовою.
2. "include": точний регулярний вираз (regex) для відбору ТІЛЬКИ товарів цього ринку з описів.
   КРИТИЧНО: НЕ включай конкретні числа, розміри, довжини, товщини чи коми (\\d+, мм, м, х, *). Include має містити лише основи слів чи назви форм товарної категорії.
3. "exclude": регулярний вираз для відсікання небажаних супутніх товарів, аксесуарів чи послуг, або "" якщо немає.

Поверни виключно валідний JSON. Без коментарів і без markdown backticks:
{{
  "title": "Назва ринку",
  "include": "регулярний|вираз",
  "exclude": ""
}}
"""

GOLD_INCLUDE_PROMPT = """Ти допомагаєш задати межу ринку (include) для нормалізації товарних описів.
Аналітик розмітив поле "{field}" значеннями: {values}.
Зараз межа виведена лише зі слів, які трапились у вибірці: {current}

Описи, що НЕ потрапляють під поточну межу, хоча є цільовими:
{missed}

Приклади цільових описів, що вже потрапляють:
{hits}
{negatives_section}
Завдання: запропонуй список коротких фрагментів регулярного виразу (основ слів), які у товарних описах ознаменовують ці значення. Враховуй відмінки й форми слова, синоніми, російські та англійські варіанти, скорочення, транслітерацію.
Правила:
- без брендів, ваг, одиниць, чисел;
- фрагмент без символу | та без груп; \\b дозволено на початку або в кінці;
- кожен фрагмент має реально траплятись у товарних описах цього ринку.

Поверни виключно валідний JSON без markdown:
{{"stems": ["основа1", "основа2"]}}
"""

RAW_INIT_PROMPT = """Ти допомагаєш налаштувати конфігурацію ринку для нормалізації товарних описів з сирого файлу (без попередньої розмітки аналітика).
Тобі надано зразок реальних товарних описів з документів:

{descriptions}
{fields_hint_section}
{composite_section}
Твоє завдання — проаналізувати ці описи і запропонувати структуру цільових полів для нормалізації:
1. Назва ринку ("title", коротка, професійна назва українською мовою за змістом товарної групи в описах).
2. Рядок ключових слів для фільтра ринку ("include", характерні основи слів товарної групи через | для регулярного виразу).
   КРИТИЧНО: НЕ включай конкретні числа, розміри, довжини, товщини чи одиниці виміру (\\d+, мм, м, х, *). Include — це категоріальний фільтр ринку, а не артикул товару.
3. Список рекомендованих полів ("fields"):
   - Торгова марка / бренд ("kind": "brand") — якщо в товарах є бренди чи виробники. Вкажи виявлені в описах власні назви брендів ("candidates": ["BrandA", "BrandB"]).
   - Категорія / Вид / Тип товару ("kind": "values", "values": ["Клас 1", "Клас 2"] — запропонуй 2-6 типових значень категорій, які чітко розрізняються в описах).
   - Фізичні вимірники за потреби ("kind": "weight_kg" для ваги, "thickness_mm" для товщини, "volume_l" для об'єму, "quantity" для кількості/фасовки).
   - Багатовимірні та складені геометричні поля:
     - "kind": "dims" для 3D габаритів виробів (товщина/ширина/довжина).
     - "kind": "section" для виробів зі складеним перерізом чи координатною серією поличок.

Поверни виключно валідний JSON. Без коментарів і без markdown backticks:
{{
  "title": "Назва ринку",
  "include": "основа1|основа2",
  "fields": [
    {{"name": "ТМ", "kind": "brand", "candidates": ["BrandA", "BrandB"]}},
    {{"name": "Type", "kind": "values", "values": ["Значення 1", "Значення 2"]}}
  ]
}}
"""

RAW_PSEUDO_LABEL_PROMPT = """Ти допомагаєш розмітити зразок товарних описів для автоматичного виведення правил фільтрації.
Нижче надано перелік цільових категоріальних полів та їх дозволених значень:
{spec}

Описи товарів:
{items}

Для кожного елемента списку зі своїм id визнач значення для кожного поля.
Значення обирай ВИКЛЮЧНО з дозволеного списку значень цього поля.
Якщо опис не відповідає жодному значенню або є сумніви — поверни порожній рядок "".

Поверни виключно JSON об'єкт виду:
{{
  "0": {{"Type": "Значення 1"}},
  "1": {{"Type": "Значення 2"}}
}}
"""

GOLD_ALIAS_PROMPT = """Ти експерт з нормалізації товарних описів та торгових марок.
Нижче наведено перелік брендів з еталонного файлу, знайдені аліаси, підозрілі слова з описів та зразки реальних описів товару.

Для кожного бренду поверни масив валідних торгових марок, їх прямих мовних транслітерацій або офіційних суббрендів чи продуктових лінійок.

ПРАВИЛА:
1. Включай ТІЛЬКИ власні назви брендів, торгових марок, офіційних лінійок та їхні прямі мовні транслітерації/варіанти написання.
2. СУВОРО ЗАБОРОНЕНО включати:
   - Загальні родові назви товарів, категорій, типів чи видів продукції.
   - Фізичні характеристики, параметри, розміри, одиниці виміру чи кольори.
   - Складники, матеріали, компоненти, сировину чи технологічні властивості.
   - Якісні прикметники, маркетингові слова чи умови пакування/постачання.
3. Якщо для бренду немає суббрендів чи транслітерацій крім уже знайдених — повертай тільки сам бренд або його точні варіанти написання.
4. Поверни виключно валідний JSON-об'єкт, де ключ — назва бренду, а значення — список знайдених назв:
{{
  "BrandName": ["BrandName", "Alias1"]
}}

Дані для аналізу:
{data_json}
"""

VALUE_KEYWORD_PROMPT = """Ти допомагаєш зіставити категоріальні мітки еталону з фрагментами товарного опису.
Для кожної мітки запропонуй короткі основи слів (3–12 літер), які стоять на початку слова в описах цієї мітки і майже не трапляються в описах інших міток того самого поля.
Не пропонуй торгові марки, власні назви, числа й одиниці виміру.
Якщо стійкої основи не видно — поверни порожній список.
Поверни виключно JSON: поле → мітка → список основ. Без пояснень і markdown.

{data_json}
"""


@dataclass
class ColumnSpec:
    name: str
    kind: str
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class MarketSchemaProposal:
    title: str
    sheet: Any
    description: str
    hs_code: str | None
    keep: list[str]
    fields: list[ColumnSpec]


@dataclass
class InitializedField:
    name: str
    kind: str
    values: list[str] = field(default_factory=list)
    known: dict[str, list[str]] = field(default_factory=dict)
    keywords: dict[str, str] = field(default_factory=dict)
    default: Any = None
    keyword_note: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class MarketBootstrapData:
    proposal: MarketSchemaProposal
    hs_codes: list[str]
    fields: list[InitializedField]
    rows_scanned: int
    positive_rows: int
    split: bool = False
    include: str = ""
    exclude: str = ""
    include_note: str = ""
    mode: str = "gold"
    keep_omitted: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


RAW_PATTERNS = [
    r"продавець|покупець|контрагент|seller|buyer",
    r"найменування|п[іi]б|стан\s*\(",
    r"податковий\s*№|іпн|tin|єдрпоу|едрпоу",
    r"область|район|місто|адреса|region|address|stran",
    r"реєстраційний|номер\s*пн|номер\s*рк|номер\s*декларац|декларац|митн",
    r"дата\s*виписки|дата\s*реєстрац|статус\s*в\s*єрпн|виключено",
    r"сума\s*пдв|сума\s*коштів|сума\s*коригуван|обсяг\s*операц|обсяги\s*постачан|база\s*оподаткуван|сума|вартість|amount|total",
    r"ціна|price",
    r"кількість|qty|quantity",
    r"одиниц|вимір|unit|uom",
    r"ставка|пільг|причина",
    r"^(?:вага,\s*кг|вага,\s*тонн|netto|brutto)$",
    r"^(?:data|m|y|im_ex|typ_d|kol1|kol2|usd|uah|eur|ukr|part|tv|tnved|netto|brutto|g31.*|g33.*|g38.*|decl_num)$",
    r"^(?:місяць|рік|month|year|date|дата)$",
]
RAW_RX = re.compile("|".join(RAW_PATTERNS), re.I)

# Колонки, які варто лишити в result: дата, кількість, ціна одиниці, вага/вартість партії.
SHORT_KEEP_RX = re.compile(
    r"дата\s*виписки"
    r"|^(?:місяць|рік|month|year|date|дата|data|m|y)$"
    r"|кількість\s*\("
    r"|^(?:кількість|kol1)$"
    r"|ціна\s*постачання\s*одиниці\s*товару"
    r"|^ціна$"
    r"|^(?:вага,\s*кг|netto)$"
    r"|^(?:вартість,\s*грн|usd|uah|ukr|im_ex|part)$",
    re.I,
)

_INCLUDE_WORD = re.compile(r"[^\W\d_]{4,}", re.U)
_INCLUDE_UNIT = re.compile(
    r"^(?:кг|kg|г|g|мм|mm|см|cm|м|m|л|l|шт|pcs|грн|uah|usd|тонн\w*)$",
    re.I,
)
_INCLUDE_STOP = {
    "для", "та", "або", "and", "the", "with", "без", "від", "при", "що", "як",
    "цей", "ця", "ці", "під", "над", "про", "товар", "послуг", "послуга",
    "назва", "опис", "код", "упаков", "упаковка",
}

_GENERIC_BRAND_STOP = _INCLUDE_STOP | {
    "товар", "товари", "послуг", "послуга", "послуги", "виріб", "вироби", "продукція",
    "опис", "назва", "код", "партія", "зразок", "пакет", "пакети", "мішок", "мішки",
    "ящик", "ящики", "коробка", "коробки", "банка", "банки", "упаков", "упаковка", "упаковки",
    "штук", "штука", "штуки", "набір", "комплект", "розмір", "габарит", "вага", "маса",
    "ціна", "вартість", "сума", "дата", "номер", "тип", "вид", "сорт", "клас", "група", "категорія",
    "призначення", "матеріал", "модель", "серія", "стандарт", "форма", "бонус", "подарунок", "акція", "промо",
    "item", "items", "product", "products", "good", "goods", "service", "services", "sample",
    "pack", "package", "packaging", "box", "bag", "set", "size", "weight", "mass",
    "price", "cost", "amount", "date", "number", "type", "kind", "class", "sort",
    "group", "category", "purpose", "material", "model", "series", "standard", "form",
    "bonus", "gift", "promo", "snack", "treat", "free", "mini", "maxi", "medium",
}
_BRAND_ALIAS_STOP = _GENERIC_BRAND_STOP


def _collect_brand_stop_words(
    title: str = "",
    fields: list[Any] | None = None,
    exclude: str = "",
    extra_stops: list[str] | set[str] | None = None,
) -> set[str]:
    """Збирає динамічні стоп-слова для брендів з контексту ринку, розмітки та YAML без хардкоду."""
    stops = set(_GENERIC_BRAND_STOP)
    if title:
        for w in _words(title):
            if len(w) >= 3:
                stops.add(w.lower())
    if exclude:
        for w in re.findall(r"[A-Za-zА-Яа-яіІїЇєЄ0-9]+", exclude):
            if len(w) >= 3:
                stops.add(w.lower())
    if fields:
        for f in fields:
            kind = getattr(f, "kind", None) or (f.get("kind") if isinstance(f, dict) else None)
            extra = getattr(f, "extra", {}) or (f.get("extra") if isinstance(f, dict) else {})
            if not isinstance(extra, dict):
                extra = {}
            custom_stops = extra.get("stop_words") or extra.get("ignore") or []
            if isinstance(custom_stops, str):
                custom_stops = re.findall(r"[A-Za-zА-Яа-яіІїЇєЄ0-9]+", custom_stops)
            for cs in custom_stops:
                stops.add(str(cs).strip().lower())

            if kind == "values":
                vals = getattr(f, "values", []) or (f.get("values") if isinstance(f, dict) else [])
                for v in vals:
                    for w in _words(str(v)):
                        if len(w) >= 3:
                            stops.add(w.lower())
            elif kind == "section":
                shapes = extra.get("shapes") or {}
                for sh in shapes:
                    stops.add(str(sh).lower())
                type_val = extra.get("type_value")
                if type_val:
                    for w in _words(str(type_val)):
                        if len(w) >= 3:
                            stops.add(w.lower())
    if extra_stops:
        for es in extra_stops:
            stops.add(str(es).strip().lower())
    return stops

_MONITOR_HEADERS = {
    "brand", "product name", "hs code", "subbrand", "form type",
    "ua company", "brand group", "producer holding", "foreign partner",
}


def is_customs_source(headers: list[str], description: str) -> bool:
    """Визначає, чи є файл митною декларацією (ВМД / Імпорт / Експорт)."""
    hl_set = {str(h).strip().upper() for h in headers if h is not None}
    desc_upper = str(description).strip().upper()
    if desc_upper in {"CCD_SD_TXT", "NAME_PRIM", "UKR", "G31_1"}:
        return True
    customs_markers = {
        "CCD_SD_TXT", "IM_EX", "TYP_D", "TNVED", "G31_1", "G33", "DECL_NUM",
        "TV", "PART", "KOL1", "KOL2", "NETTO", "BRUTTO", "NAME_PRIM", "UKR",
    }
    if bool(hl_set & customs_markers):
        return True
    for h in hl_set:
        if "ДЕКЛАРАЦ" in h or "ВМД" in h or "МИТН" in h:
            return True
    return False


def is_monitoring_source(headers: list[str]) -> bool:
    """Зібраний моніторинг (Brand / Product name), не накладна і не ВМД."""
    if is_customs_source(headers, ""):
        return False
    joined = " ".join(str(h).lower() for h in headers if h)
    if any(w in joined for w in ("номенклатур", "уктзед", "продавець", "єрпн", "податков")):
        return False
    names = {str(h).strip().lower() for h in headers if h}
    hits = sum(1 for h in names if h in _MONITOR_HEADERS or h.startswith("volume"))
    return hits >= 2


def overlay_source_template(
    proposal: MarketSchemaProposal, src: ResolvedSource
) -> list[str]:
    """Канонічний опис / код / keep з шаблону ПДВ або митниці. Технічне не стає fields."""
    if src.kind == "unknown":
        return []
    if src.description:
        proposal.description = src.description
    if src.hs_code:
        proposal.hs_code = src.hs_code
    omitted = [c for c in proposal.keep if c not in src.keep]
    proposal.keep = list(src.keep)
    skip = {proposal.description, proposal.hs_code, *src.keep}
    proposal.fields = [
        f
        for f in proposal.fields
        if f.name not in skip and not RAW_RX.search(str(f.name).strip())
    ]
    return omitted


def select_keep_columns(keep: list[str]) -> tuple[list[str], list[str]]:
    """Короткий keep для result; решту технічних колонок відкладає."""
    short, omitted = [], []
    for h in keep:
        if SHORT_KEEP_RX.search(str(h).strip()):
            short.append(h)
        else:
            omitted.append(h)
    if not short and keep:
        return list(keep), []
    return short, omitted


def select_hs_prefixes(counter: Counter[str]) -> tuple[list[str], str | None]:
    """Лишає коди, лише якщо є явний домінант (≥50%). Інакше аналітик впише сам."""
    if not counter:
        return [], None
    total = sum(counter.values())
    ranked = counter.most_common()
    top_share = ranked[0][1] / total
    if top_share < 0.5:
        preview = ", ".join(f"{c} {n / total:.0%}" for c, n in ranked[:4])
        return [], f"коди УКТЗЕД неоднорідні ({preview}) — впишіть market.hs_codes вручну"
    picked: list[str] = []
    cum = 0
    for code, n in ranked[:5]:
        share = n / total
        if picked and share < 0.15:
            break
        picked.append(code)
        cum += n
        if cum / total >= 0.9 or len(picked) >= 3:
            break
    return picked, None


def draft_title_and_include(descriptions: list[str], max_terms: int = 8) -> tuple[str, str]:
    """Чернетка title/include з частих токенів опису (без прив'язки до ринку)."""
    if not descriptions:
        return "Новий ринок", ""
    df: Counter[str] = Counter()
    surface: dict[str, Counter[str]] = {}
    n = len(descriptions)
    for d in descriptions:
        seen: set[str] = set()
        for m in _INCLUDE_WORD.finditer(str(d).lower()):
            tok = m.group(0)
            if _INCLUDE_UNIT.match(tok) or tok in _INCLUDE_STOP:
                continue
            key = fold(tok)
            if len(key) < 4:
                continue
            if key not in seen:
                df[key] += 1
                seen.add(key)
            surface.setdefault(key, Counter())[tok] += 1
    terms: list[str] = []
    for key, c in df.most_common():
        share = c / n
        if share < 0.12:
            continue
        word = surface[key].most_common(1)[0][0]
        terms.append(word)
        if len(terms) >= max_terms:
            break
    include = "|".join(re.escape(t) for t in terms)
    title = "Новий ринок"
    if df:
        top_key, top_c = df.most_common(1)[0]
        if top_c / n >= 0.28:
            top_word = surface[top_key].most_common(1)[0][0]
            title = top_word[0].upper() + top_word[1:]
    return title, include


def detect_dataset_mode(
    headers: list[str],
    sample: list[list[Any]],
    description: str,
    hs_code: str | None,
) -> tuple[str, list[str]]:
    """Повертає ('gold' | 'raw', список знайдених колонок розмітки аналітика)."""
    markup_cols = []
    desc_clean = description.strip()
    hs_clean = hs_code.strip() if hs_code else None

    for h in headers:
        h_str = str(h).strip()
        if h_str == desc_clean or (hs_clean and h_str == hs_clean):
            continue
        if RAW_RX.search(h_str):
            continue
        col_idx = headers.index(h)
        has_val = any(
            col_idx < len(row) and row[col_idx] is not None and str(row[col_idx]).strip() != ""
            for row in sample
        )
        if has_val:
            markup_cols.append(h_str)

    mode = "gold" if markup_cols else "raw"
    return mode, markup_cols


def _format_sample(headers: list[Any], sample: list[list[Any]]) -> str:
    lines = []
    for row_idx, r in enumerate(sample[:5], start=1):
        pairs = []
        for h, val in zip(headers, r):
            if val is not None and str(val).strip() != "":
                val_str = str(val).strip().replace("\n", " ")
                if len(val_str) > 50:
                    val_str = val_str[:47] + "…"
                pairs.append(f"{h}: {val_str}")
        lines.append(f"Рядок {row_idx}: " + "; ".join(pairs[:45]))
    return "\n".join(lines)


def _vertex_json(llm: Any, prompt: str) -> str | None:
    """Відповідь Vertex generateContent. Немає requests або збій мережі — None, далі евристика."""
    try:
        import requests

        url = (
            f"{llm.endpoint}/v1/projects/{llm.project}/locations/{llm.location}"
            f"/publishers/google/models/{llm.model}:generateContent"
        )
        headers_http = {
            "Authorization": f"Bearer {llm._token()}",
            "Content-Type": "application/json",
        }
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
            },
        }
        response = requests.post(url, headers=headers_http, json=body, timeout=llm.timeout)
        if response.status_code >= 400:
            try:
                reason = response.json()["error"]["message"]
            except Exception:  # noqa: BLE001
                reason = response.text
            llm.last_error = f"HTTP {response.status_code}: {str(reason).splitlines()[0][:200]}"
            return None
        return response.json()["candidates"][0]["content"]["parts"][0]["text"]
    except Exception as e:  # noqa: BLE001
        llm.last_error = f"{type(e).__name__}: {str(e)[:200]}"
        return None


def _call_llm_json(llm: Any, prompt: str) -> dict | None:
    """Викликає LLM і повертає розпарсений JSON (або None при помилці/відсутності)."""
    if not llm or getattr(llm, "name", None) in {"none", "noop", None}:
        return None
    if hasattr(llm, "generate_json"):
        res = llm.generate_json(prompt)
        if isinstance(res, dict):
            return res
    if hasattr(llm, "_token") and hasattr(llm, "project"):
        resp_text = _vertex_json(llm, prompt)
        if resp_text:
            try:
                data = json.loads(resp_text)
                if isinstance(data, dict):
                    return data
            except (json.JSONDecodeError, ValueError):
                return None
    elif hasattr(llm, "fill"):
        res = llm.fill([(prompt, [])])
        if res and isinstance(res, list) and isinstance(res[0], dict) and res[0]:
            return res[0]
    return None


def refine_gold_aliases_with_llm(
    brand_data: list[dict[str, Any]],
    llm: Any = None,
    stop_words: set[str] | None = None,
) -> dict[str, list[str]]:
    """Пакує всі бренди у компактний JSON та викликає LLM за 1 (або мінімум) викликів.

    Використовує строгу валідацію, щоб запобігти галюцинаціям: повернені аліаси
    мають бути присутніми в описах або відповідати фонетиці бренду.
    """
    if not brand_data or not llm or getattr(llm, "name", None) in {"none", "noop", None}:
        return {}

    out: dict[str, list[str]] = {}
    chunk_size = 30  # До 30 брендів на один компактний запит для збереження лімітів
    stops = stop_words if stop_words is not None else _GENERIC_BRAND_STOP

    for i in range(0, len(brand_data), chunk_size):
        chunk = brand_data[i:i + chunk_size]
        items_for_prompt = []
        brand_sample_map: dict[str, list[str]] = {}
        for item in chunk:
            b_name = item["brand"]
            brand_sample_map[b_name] = item.get("samples", [])
            items_for_prompt.append({
                "brand": b_name,
                "found_aliases": item.get("aliases", []),
                "candidates": item.get("candidates", []),
                "sample_descriptions": item.get("samples", []),
            })

        data_str = json.dumps(items_for_prompt, ensure_ascii=False, indent=1)
        prompt = GOLD_ALIAS_PROMPT.format(data_json=data_str)
        result = _call_llm_json(llm, prompt)
        if not result or not isinstance(result, dict):
            continue

        for brand_key, aliases_val in result.items():
            if not isinstance(aliases_val, list):
                continue
            matched_b = next((b for b in brand_sample_map if b.lower() == str(brand_key).lower()), None)
            if not matched_b:
                continue

            samples_joined = " ".join(brand_sample_map[matched_b]).lower()
            valid_aliases: list[str] = []
            for a in aliases_val:
                a_str = str(a).strip()
                if len(a_str) < 2 or a_str.lower() in stops:
                    continue
                # Перевірка: окремі токени аліасу не мають бути стоп-словами
                a_toks = _words(a_str)
                if any(t.lower() in stops for t in a_toks):
                    continue
                # Валідація: аліас або транслітерація бренду, або реально присутній в описі (якщо це власна назва)
                if _words_match_brand(a_str, matched_b):
                    valid_aliases.append(a_str)
                elif a_str.lower() in samples_joined and (a_str.isupper() or a_str[0].isupper()):
                    # Перевіряємо, що це не родове слово чи одне слово багатослівного бренду
                    b_toks_f = [fold(t) for t in _words(matched_b)]
                    if fold(a_str) not in b_toks_f:
                        valid_aliases.append(a_str)
            if valid_aliases:
                out.setdefault(matched_b, []).extend(valid_aliases)

    return out


def _suggest_value_stems(llm: Any, results: dict[str, ValueKeywordResult]) -> dict[str, dict[str, list[str]]]:
    """Один виклик: додаткові основи для values. Далі їх перевіряє та сама статистика."""
    if not results or not llm or getattr(llm, "name", None) in {"none", "noop", None}:
        return {}
    payload = []
    allowed: dict[str, set[str]] = {}
    for name, res in results.items():
        if not res.samples:
            continue
        allowed[name] = set(res.samples)
        payload.append({
            "field": name,
            "labels": {lab: {"samples": samples} for lab, samples in res.samples.items()},
        })
    if not payload:
        return {}
    raw = _call_llm_json(llm, VALUE_KEYWORD_PROMPT.format(
        data_json=json.dumps(payload, ensure_ascii=False),
    ))
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, list[str]]] = {}
    for field_name, labels in raw.items():
        if field_name not in allowed or not isinstance(labels, dict):
            continue
        cleaned: dict[str, list[str]] = {}
        for lab, stems in labels.items():
            if lab not in allowed[field_name] or not isinstance(stems, list):
                continue
            vals = [str(item).strip() for item in stems if str(item).strip()]
            if vals:
                cleaned[str(lab)] = vals[:8]
        if cleaned:
            out[str(field_name)] = cleaned
    return out


def _learn_value_keywords(
    data: list,
    proposal: MarketSchemaProposal,
    desc_idx: int | None,
    field_indices: dict[str, int],
    llm: Any = None,
) -> dict[str, ValueKeywordResult]:
    if desc_idx is None:
        return {}
    brand_idx = next(
        (field_indices[f.name] for f in proposal.fields
         if f.kind == "brand" and f.name in field_indices),
        None,
    )
    cached: dict[str, list[tuple[str, str, str]]] = {}
    results: dict[str, ValueKeywordResult] = {}
    for f in proposal.fields:
        if f.kind != "values" or f.name not in field_indices:
            continue
        idx = field_indices[f.name]
        pairs: list[tuple[str, str, str]] = []
        for raw in data[1:]:
            if not raw:
                continue
            row = list(raw) if not isinstance(raw, list) else raw
            if idx >= len(row):
                continue
            label = str(row[idx] or "").strip()
            if not label:
                continue
            desc = str(row[desc_idx] or "").strip() if desc_idx < len(row) else ""
            brand = ""
            if brand_idx is not None and brand_idx < len(row) and row[brand_idx] not in (None, ""):
                brand = str(row[brand_idx]).strip()
            pairs.append((desc, label, brand))
        cached[f.name] = pairs
        results[f.name] = induce_value_keywords(pairs)
    suggested = _suggest_value_stems(llm, results)
    for name, stems in suggested.items():
        if stems and name in cached:
            results[name] = induce_value_keywords(cached[name], extra_stems=stems)
    return results


def _format_sample_descriptions(descriptions: list[str]) -> str:
    lines = []
    for idx, d in enumerate(descriptions[:12], start=1):
        s = str(d).strip().replace("\n", " ")
        lines.append(f"{idx}. {s}")
    return "\n".join(lines)


def propose_schema_with_llm(
    headers: list[Any],
    sample: list[list[Any]],
    sheet_name: Any,
    llm: Any = None,
) -> MarketSchemaProposal:
    """Викликає LLM (або евристику за відсутності) для визначення семантики колонок еталону."""
    header_strs = [str(h) for h in headers if h is not None and str(h).strip()]
    sample_text = _format_sample(header_strs, sample)
    headers_json = json.dumps(header_strs, ensure_ascii=False, indent=2)

    if llm and getattr(llm, "name", None) not in {"none", "noop", None}:
        prompt = INIT_PROMPT.format(
            sheet=sheet_name,
            headers=headers_json,
            sample=sample_text,
        )
        data = _call_llm_json(llm, prompt)
        if data and isinstance(data, dict) and "description" in data:
            return _parse_proposal_dict(data, sheet_name, header_strs)

    return _heuristic_schema_proposal(header_strs, sample, sheet_name)


_SCOPE_WORD = re.compile(r"[A-Za-zА-Яа-яіІїЇєЄ0-9]+")
_SCOPE_SHAPE_DASH = re.compile(
    r"\b([A-ZА-ЯІЇЄҐ0-9][A-Za-zА-Яа-яіІїЇєЄ0-9]{0,4})\s*[-–—]\s*([A-Za-zА-Яа-яіІїЇєЄ]+)"
)


def _scope_prompt_words(prompt: str) -> list[str]:
    """Слова фокусу довжиною від 3 символів, у порядку введення (без стоп-слів)."""
    return [
        w for w in _SCOPE_WORD.findall(prompt)
        if len(w) >= 3 and w.lower() not in _INCLUDE_STOP
    ]


def _pattern_match_count(pattern: str, descriptions: list[str]) -> int:
    try:
        rx = re.compile(pattern, re.I)
    except re.error:
        return -1
    return sum(1 for desc in descriptions if rx.search(desc))


def _include_from_scope_prompt(
    descriptions: list[str],
    words: list[str],
    scope_prompt: str = "",
) -> str:
    """Чернетка include з токенів фокусу і синтаксису вибірки.

    Слово після дефісу форми береться з рядків, де воно збігається з токеном фокусу.
    Перший токен промпта не підставляється на це місце, якщо в даних там інше слово.
    Токен, якого немає у вибірці, у шаблон не потрапляє.
    Для структурних товарів (форма + дефіс + суфікс) генерується точний синтаксичний
    шаблон без широких одиночних слів, щоб уникнути вибірки сторонніх товарів
    з порожніми полями розмітки перерізу.
    """
    if not words:
        return ""
    word_rx = [(w, re.compile(re.escape(w), re.I)) for w in words]
    hits: Counter[str] = Counter()
    suffix_hits: Counter[str] = Counter()
    shapes: set[str] = set()
    for desc in descriptions:
        matched = [w for w, rx in word_rx if rx.search(desc)]
        if not matched:
            continue
        hits.update(matched)
        found = _SCOPE_SHAPE_DASH.search(desc)
        if not found:
            continue
        suffix_words = [w for w, rx in word_rx if rx.search(found.group(2))]
        if not suffix_words:
            continue
        shapes.add(found.group(1))
        suffix_hits.update(suffix_words)

    present = [w for w in words if hits[w]]
    if shapes and suffix_hits:
        order = {w: i for i, w in enumerate(words)}
        suffixes = sorted(suffix_hits, key=lambda w: (-suffix_hits[w], order.get(w, 0)))

        all_shapes = set(shapes)
        for s in list(all_shapes):
            if len(s) == 1 and s.lower() in ("c", "с"):
                all_shapes.add("C")
                all_shapes.add("С")

        prompt_tokens = _SCOPE_WORD.findall(scope_prompt or "")
        prompt_shapes = {
            s for s in all_shapes
            if any(p.lower() == s.lower() for p in prompt_tokens)
        }
        active_shapes = prompt_shapes if prompt_shapes else all_shapes

        shape_pat = (
            re.escape(next(iter(active_shapes)))
            if len(active_shapes) == 1
            else "(?:" + "|".join(re.escape(s) for s in sorted(active_shapes)) + ")"
        )
        suffix_pat = (
            re.escape(suffixes[0])
            if len(suffixes) == 1
            else "(?:" + "|".join(re.escape(w) for w in suffixes) + ")"
        )
        return f"{shape_pat}\\s*[-–—]\\s*{suffix_pat}"
    return "|".join(re.escape(w) for w in (present or words))


def _is_overfitted_include(pattern: str) -> bool:
    """Виявляє, чи regex містить оверфітинг на конкретні розміри/числа артикулу замість категорії."""
    if not pattern:
        return False
    # Числа з комами (\d+,\d+), розмірні ланцюжки (\d+х\d+), або одиниці з числами (\d+.*мм, \d+.*м)
    if re.search(r"\\d\+?[,.]\\d\+?", pattern):
        return True
    if re.search(r"\\d\+?\s*[xх×*]\s*\\d\+?", pattern):
        return True
    if re.search(r"\\d\+?\s*(?:мм|mm|м|m)\b", pattern, re.I):
        return True
    # Наявність екранованих дужок зі специфікацією чисел
    return bool(r"\(" in pattern and r"\)" in pattern and r"\d" in pattern)


def _composite_section_include(comp: InitializedField) -> str:
    """Генерує структурний include з виявлених форм і суфікса перерізу."""
    if comp.kind != "section":
        return ""
    extra = comp.extra or {}
    shapes = sorted(extra.get("shapes", {}).keys())
    type_val = extra.get("type_value") or ""
    if not shapes:
        return ""
    all_shapes = set(shapes)
    for s in list(all_shapes):
        if len(s) == 1 and s.lower() in ("c", "с"):
            all_shapes.add("C")
            all_shapes.add("С")
    shape_pat = "|".join(re.escape(s) for s in sorted(all_shapes))
    suffix_pat = re.escape(type_val.lower()) if type_val else r"[A-Za-zА-Яа-яіІїЇєЄ]+"
    return f"(?:{shape_pat})\\s*[-–—]\\s*{suffix_pat}"


def resolve_raw_market_scope(
    descriptions: list[str],
    scope_prompt: str | None = None,
    include_override: str | None = None,
    exclude_override: str | None = None,
    llm: Any = None,
) -> tuple[str, str, str]:
    """Визначає title, include та exclude для сирого ринку (гібридно: prompt користувача, LLM або синтаксис)."""
    if include_override is not None:
        title = scope_prompt.strip().capitalize() if scope_prompt else "Новий ринок"
        return title, include_override.strip(), (exclude_override or "").strip()

    if scope_prompt and str(scope_prompt).strip():
        sp = str(scope_prompt).strip()
        words = _scope_prompt_words(sp)
        offline_inc = (
            _include_from_scope_prompt(descriptions, words, scope_prompt=sp)
            if words
            else sp
        )
        if llm and getattr(llm, "name", None) not in {"none", "noop", None}:
            prompt_text = RAW_SCOPE_PROMPT.format(
                prompt=sp,
                descriptions=_format_sample_descriptions(descriptions[:40]),
            )
            data = _call_llm_json(llm, prompt_text)
            if data and isinstance(data, dict):
                title = str(data.get("title") or sp.capitalize())
                inc = str(data.get("include") or "").strip()
                exc = str(data.get("exclude") or (exclude_override or "")).strip()
                if inc:
                    offline_hits = _pattern_match_count(offline_inc, descriptions)
                    llm_hits = _pattern_match_count(inc, descriptions)
                    if _is_overfitted_include(inc) or (
                        offline_hits > 0 and llm_hits < int(offline_hits * 0.75)
                    ):
                        inc = offline_inc
                    return title, inc, exc

        return sp.capitalize(), offline_inc, (exclude_override or "").strip()

    title, inc = draft_title_and_include(descriptions)
    return title, inc, (exclude_override or "").strip()


def propose_raw_fields_with_llm(
    descriptions: list[str],
    llm: Any = None,
    fields_hint: list[str] | None = None,
    comp: InitializedField | None = None,
) -> tuple[str, str, list[InitializedField]]:
    """Викликає LLM (або евристику) для формування рекомендованих полів для сирого файлу."""
    if not descriptions:
        return _heuristic_raw_fields(descriptions, fields_hint=fields_hint)

    if comp is None:
        comp = _detect_composite_raw_field(descriptions)

    if llm and getattr(llm, "name", None) not in {"none", "noop", None}:
        hint_sec = ""
        if fields_hint:
            hint_sec = (
                "Користувач просить обов'язково включити такі категоріальні поля:\n"
                + "\n".join(f"- {f}" for f in fields_hint)
                + "\nДля кожного з них обов'язково створи kind: values та запропонуй типовий список значень values.\n\n"
            )
        composite_sec = ""
        if comp and comp.kind == "section":
            composite_sec = (
                "УВАГА: В описах виявлено параметричний геометричний переріз (kind: section), "
                "який уже автоматично витягує форму виробу (Shape), товщину (Thickness, m), "
                "довжину (Length, m) та розміри поличок (d1..dn).\n"
                "СУВОРО ЗАБОРОНЕНО створювати окремі поля для довжини, товщини, форми чи типу виробу.\n"
                "Запропонуй торгову марку (kind: brand) та ДОДАТКОВІ якісні характеристики товару "
                "(наприклад, покриття, матеріал чи марка, kind: values).\n\n"
            )
        prompt = RAW_INIT_PROMPT.format(
            descriptions=_format_sample_descriptions(descriptions),
            fields_hint_section=hint_sec,
            composite_section=composite_sec,
        )
        data = _call_llm_json(llm, prompt)
        if data and isinstance(data, dict) and "fields" in data:
            title = str(data.get("title") or "Новий ринок")
            include_hint = str(data.get("include") or "").strip()
            if _is_overfitted_include(include_hint):
                include_hint = ""
            fields = []
            for f in data.get("fields") or []:
                if not isinstance(f, dict) or not f.get("name"):
                    continue
                fname = str(f["name"]).strip()
                kind = str(f.get("kind") or "text").strip().lower()
                if kind not in KNOWN_KINDS:
                    kind = "text"
                vals = [str(v) for v in (f.get("values") or []) if str(v).strip()]
                extra = {k: v for k, v in f.items() if k not in ("name", "kind", "values")}
                fields.append(InitializedField(name=fname, kind=kind, values=vals, extra=extra))
            if fields_hint:
                for fh in fields_hint:
                    fh_clean = str(fh).strip()
                    if fh_clean and not any(f.name.lower() == fh_clean.lower() for f in fields):
                        fields.append(InitializedField(name=fh_clean, kind="values", values=[]))

            if comp:
                fields = _clean_duplicate_section_fields(fields, comp)

            if fields:
                if not include_hint:
                    if comp and comp.kind == "section":
                        include_hint = _composite_section_include(comp)
                    else:
                        _title, include_hint = draft_title_and_include(descriptions)
                        if title in {"", "Новий ринок"}:
                            title = _title
                return title, include_hint, fields

    return _heuristic_raw_fields(descriptions, fields_hint=fields_hint)


def _detect_composite_raw_field(descriptions: list[str]) -> InitializedField | None:
    """Синтаксичний аналіз зразків описів для визначення багатовимірних розмірів або перерізу."""
    if not descriptions:
        return None
    n = len(descriptions)

    chain_section_matches = 0
    discovered_shapes: set[str] = set()
    dominant_words: Counter[str] = Counter()
    max_segments = 3
    box_matches = 0

    for d in descriptions:
        m_chain = re.search(r"(\d+(?:[.,]\d+)?(?:\s*[xх×*]\s*\d+(?:[.,]\d+)?){2,})", d)
        has_len_m = bool(re.search(r"\b\d+(?:[.,]\d+)?\s*м(?![а-яa-z])", d, re.I))
        m_pref = re.search(
            r"\b([A-ZА-ЯІЇЄҐ0-9][A-Za-zА-Яа-яіІїЇєЄ0-9]{0,4})\s*[-–—]\s*([A-Za-zА-Яа-яіІїЇєЄ]{3,})",
            d,
        )
        shape = m_pref.group(1) if m_pref else None

        if m_chain:
            segs = re.split(r"\s*[xх×*]\s*", m_chain.group(1))
            max_segments = max(max_segments, len(segs))
            if len(segs) >= 4 or (len(segs) >= 3 and (has_len_m or shape)):
                chain_section_matches += 1
                if shape:
                    discovered_shapes.add(shape)
                if m_pref:
                    dominant_words[m_pref.group(2).capitalize()] += 1
            elif len(segs) == 3 and not has_len_m:
                box_matches += 1

    is_section = (chain_section_matches >= 8) or (
        n > 0 and (chain_section_matches / n) >= 0.05 and chain_section_matches >= 3
    )
    if is_section and (discovered_shapes or max_segments >= 4):
        shapes: dict[str, str] = {}
        for s in sorted(discovered_shapes):
            if len(s) == 1 and s.lower() in ("c", "с"):
                shapes[s] = "(?i)^[cс][\\s-]*"
            elif len(s) == 1:
                shapes[s] = f"(?i)^{s}[\\s-]*"
            else:
                shapes[s] = s.lower()

        dims_count = min(max_segments, 5)
        type_val = dominant_words.most_common(1)[0][0] if dominant_words else ""
        extra = {
            "type_column": "Type",
            "type_value": type_val,
            "shape_column": "Shape",
            "shapes": shapes,
            "thickness_column": "Thickness, m",
            "length_column": "Length, m",
            "dims": [f"d{i}, m" for i in range(1, dims_count + 1)],
        }
        return InitializedField(name="section", kind="section", extra=extra)

    is_box = (box_matches >= 8) or (
        n > 0 and (box_matches / n) >= 0.05 and box_matches >= 3
    )
    if is_box:
        extra = {
            "thickness": "Thickness, mm",
            "width": "Width, mm",
            "length": "Length, mm",
            "thickness_range": [10, 400],
            "width_range": [100, 2000],
            "length_range": [200, 20000],
        }
        return InitializedField(name="dims", kind="dims", extra=extra)

    return None


def _clean_duplicate_section_fields(
    fields: list[InitializedField],
    comp: InitializedField,
) -> list[InitializedField]:
    """Видаляє поля, які дублюють витяг параметрів складеного перерізу (section).

    Поле section вже містить:
    - Type (type_column / type_value)
    - Shape (shape_column / shapes)
    - Thickness, m (thickness_column)
    - Length, m (length_column)
    - d1..dn, m (dims)
    Окремі поля length_m, thickness_mm, повторні values з формами перерізу видаляються,
    а канонічне поле section отримує повний extra з синтаксичного аналізу даних.
    """
    if comp.kind != "section":
        return fields

    extra = comp.extra or {}
    type_col = str(extra.get("type_column") or "").strip().lower()
    shape_col = str(extra.get("shape_column") or "").strip().lower()
    len_col = str(extra.get("length_column") or "").strip().lower()
    thick_col = str(extra.get("thickness_column") or "").strip().lower()
    known_shapes = {str(s).strip().lower() for s in (extra.get("shapes") or {})}
    dims = {str(d).strip().lower() for d in (extra.get("dims") or [])}

    blocked_kinds = {"length_m", "thickness_mm"}
    cleaned: list[InitializedField] = []

    for f in fields:
        if f.kind == "section":
            continue
        if f.kind in blocked_kinds:
            continue

        fname_l = f.name.strip().lower()
        if fname_l in (type_col, shape_col, len_col, thick_col) or fname_l in dims:
            continue

        # Якщо values дублюють форми перерізу (наприклад ["Z-профіль", "U-профіль"] або ["Z", "U"])
        if f.kind in ("values", "text") and f.values:
            val_shapes = 0
            for v in f.values:
                v_clean = str(v).strip().lower()
                prefix = v_clean.split("-")[0].strip()
                if v_clean in known_shapes or prefix in known_shapes:
                    val_shapes += 1
            if val_shapes >= max(1, len(f.values) // 2):
                continue

        # Перевірка на назву поля, пов'язану з довжиною чи товщиною
        if any(w in fname_l for w in ("довжин", "товщин", "length", "thickness")):
            continue

        cleaned.append(f)

    # Канонічне поле section з повним extra від синтаксичного аналізатора
    cleaned.append(
        InitializedField(
            name="section",
            kind="section",
            extra=dict(comp.extra),
        )
    )
    return cleaned


def _heuristic_raw_fields(
    descriptions: list[str],
    fields_hint: list[str] | None = None,
) -> tuple[str, str, list[InitializedField]]:
    """Евристичний шаблон полів для сирого ринку."""
    title, include = draft_title_and_include(descriptions)
    fields = [
        InitializedField(name="ТМ", kind="brand", known={}),
    ]
    if fields_hint:
        for fh in fields_hint:
            fh_clean = str(fh).strip()
            if fh_clean and not any(f.name.lower() == fh_clean.lower() for f in fields):
                fields.append(InitializedField(name=fh_clean, kind="values", values=[]))
    else:
        fields.append(InitializedField(name="Type", kind="values", values=[]))

    composite = _detect_composite_raw_field(descriptions)
    if composite:
        if composite.kind == "section":
            fields = _clean_duplicate_section_fields(fields, composite)
        else:
            fields.append(composite)
    else:
        has_weight = any(re.search(r"(?:^|[^\wа-яіїєґ])(кг|kg|кілограм\w*)(?:[^\wа-яіїєґ]|$)", d, re.I) for d in descriptions)
        has_dims = any(re.search(r"(?:^|[^\wа-яіїєґ])(мм|mm|міліметр\w*)(?:[^\wа-яіїєґ]|$)", d, re.I) for d in descriptions)
        if has_weight:
            fields.append(InitializedField(name="Вага за штуку, кг", kind="weight_kg"))
        if has_dims:
            fields.append(InitializedField(name="Товщина, мм", kind="thickness_mm"))

    return title, include, fields


def _parse_proposal_dict(
    data: dict, sheet_name: Any, valid_headers: list[str]
) -> MarketSchemaProposal:
    valid_set = set(valid_headers)
    desc = data.get("description")
    if desc not in valid_set:
        desc = _find_best_match(desc, valid_headers) or valid_headers[0]

    hs = data.get("hs_code")
    if hs and hs not in valid_set:
        hs = _find_best_match(hs, valid_headers)

    keep = [c for c in (data.get("keep") or []) if c in valid_set]

    fields = []
    for f in data.get("fields") or []:
        if not isinstance(f, dict):
            continue
        fname = f.get("name")
        kind = str(f.get("kind") or "text").strip().lower()
        if kind not in KNOWN_KINDS:
            kind = "text"
        if kind in ("section", "dims"):
            extra = {k: v for k, v in f.items() if k not in ("name", "kind")}
            fields.append(ColumnSpec(name=fname or kind, kind=kind, extra=extra))
            continue
        if fname not in valid_set:
            fname = _find_best_match(fname, valid_headers)
        if not fname or fname in {desc, hs} or fname in keep:
            continue
        fields.append(ColumnSpec(name=fname, kind=kind))

    return MarketSchemaProposal(
        title=str(data.get("title") or "Новий ринок"),
        sheet=sheet_name,
        description=str(desc),
        hs_code=str(hs) if hs else None,
        keep=keep,
        fields=fields,
    )


def _find_best_match(target: Any, headers: list[str]) -> str | None:
    if not target:
        return None
    t_clean = str(target).strip().casefold()
    for h in headers:
        if h.casefold() == t_clean:
            return h
    return None


_CYR_TO_LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "є": "ye", "ж": "zh",
    "з": "z", "и": "y", "і": "i", "ї": "yi", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f",
    "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ю": "yu", "я": "ya",
    "ё": "yo", "ы": "y", "э": "e",
}


def _translit(s: str) -> str:
    res = []
    for ch in s.lower():
        res.append(_CYR_TO_LAT.get(ch, ch))
    return "".join(res)


def _words_match_brand(word: str, brand: str) -> bool:
    """Перевіряє, чи слово/фраза в тексті є прямим варіантом або транслітерацією бренду."""
    wf = fold(word)
    bf = fold(brand)
    if wf == bf:
        return True

    # Для багатослівних брендів (напр. "Alpha Beta") не дозволяємо одне коротке слово (напр. "Alpha")
    b_toks = _words(brand)
    w_toks = _words(word)
    if len(b_toks) > 1 and len(w_toks) == 1:
        return False
    if len(b_toks) != len(w_toks):
        return False

    w_ph = _norm_phonetic(_translit_to_lat(word))
    b_ph = _norm_phonetic(_translit_to_lat(brand))
    if w_ph and b_ph and w_ph == b_ph:
        return True

    # Довжина повинна бути приблизно однаковою
    if abs(len(wf) - len(bf)) > 2:
        return False

    try:
        from rapidfuzz import fuzz

        if fuzz.ratio(wf, bf) >= 85.0:
            return True
        return bool(w_ph and b_ph and fuzz.ratio(w_ph, b_ph) >= 85.0)
    except ImportError:
        import difflib

        if difflib.SequenceMatcher(None, wf, bf).ratio() >= 0.85:
            return True
        return bool(w_ph and b_ph and difflib.SequenceMatcher(None, w_ph, b_ph).ratio() >= 0.85)


def _is_numeric(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return True
    s = str(val).strip().replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        float(s)
        return True
    except ValueError:
        return False


def _infer_measure_kind(header: str) -> str:
    """Визначає фізичний вимірник за стандартними одиницями СІ (не залежить від ринку)."""
    hl = header.lower()
    # Якщо заголовок є індексованим координатно-геометричним слотом (d1, d2, dim1 тощо), це не скалярний вимірник
    if re.search(r"^[a-zа-я_]+\d+(?:[^\w].*)?$", hl):
        return "text"
    # Якщо це товщина, це не довжина (наприклад "Thickness, m")
    if re.search(r"товщ|thick", hl):
        if re.search(r"(?:^|[^\wа-яіїєґ])(мм|mm|міліметр\w*|millimeter\w*)(?:[^\wа-яіїєґ]|$)", hl):
            return "thickness_mm"
        return "text"
    if re.search(r"(?:^|[^\wа-яіїєґ])(кг|kg|кілограм\w*|kilogram\w*)(?:[^\wа-яіїєґ]|$)", hl):
        return "weight_kg"
    if re.search(r"(?:^|[^\wа-яіїєґ])(мм|mm|міліметр\w*|millimeter\w*)(?:[^\wа-яіїєґ]|$)", hl):
        return "thickness_mm"
    if re.search(r"(?:^|[^\wа-яіїєґ])(л|l|літр\w*|liter\w*)(?:[^\wа-яіїєґ]|$)", hl):
        return "volume_l"
    if re.search(r"(?:^|[^\wа-яіїєґ])(м|m|метр\w*|meter\w*)(?:[^\wа-яіїєґ]|$)", hl):
        return "length_m"
    if re.search(r"(?:^|[^\wа-яіїєґ])(шт|pcs|штук\w*|pieces?)(?:[^\wа-яіїєґ]|$)", hl):
        return "quantity"
    return "text"


def _detect_composite_section_or_dims(
    headers: list[str], sample: list[list[Any]]
) -> tuple[list[ColumnSpec], set[str]]:
    """Абстрактне виявлення складених геометричних вимірників (section або dims) за структурою колонок."""
    consumed: set[str] = set()
    specs: list[ColumnSpec] = []

    # 1. Пошук індексованих координатних слотів (наприклад d1, d2... або dim1, dim2...)
    slot_rx = re.compile(r"^([a-zA-Zа-яА-Я_]+)(\d+)(.*)$")
    slot_groups: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for h in headers:
        m = slot_rx.match(h.strip())
        if m:
            pfx = m.group(1).lower()
            idx = int(m.group(2))
            sfx = m.group(3).strip().lower()
            slot_groups.setdefault((pfx, sfx), []).append((idx, h))

    for (pfx, sfx), items in slot_groups.items():
        if len(items) >= 2:
            sorted_dims = [h for idx, h in sorted(items, key=lambda x: x[0])]
            shape_col = next(
                (
                    h
                    for h in headers
                    if re.search(r"(?:^|[^\w])(shape|форма|переріз|section)(?:[^\w]|$)", h, re.I)
                ),
                None,
            )
            thick_col = next(
                (
                    h
                    for h in headers
                    if re.search(r"(?:^|[^\w])(thickness|товщин\w*)(?:[^\w]|$)", h, re.I)
                ),
                None,
            )
            len_col = next(
                (
                    h
                    for h in headers
                    if re.search(r"(?:^|[^\w])(length|довжин\w*)(?:[^\w]|$)", h, re.I)
                    and not re.search(r"r\.?m|погон", h, re.I)
                ),
                None,
            )
            type_col = next(
                (h for h in headers if re.search(r"^(?:type|тип)$", h.strip(), re.I)),
                None,
            )

            if shape_col or thick_col:
                shapes: dict[str, str] = {}
                if shape_col:
                    sc_idx = headers.index(shape_col)
                    unique_shapes = set()
                    for row in sample:
                        if sc_idx < len(row) and row[sc_idx]:
                            v = str(row[sc_idx]).strip()
                            if v and v.lower() not in ("no", "none", "false", "0"):
                                unique_shapes.add(v)
                    for sh in sorted(unique_shapes):
                        if len(sh) == 1 and sh.lower() in ("c", "с"):
                            shapes[sh] = "(?i)^[cс][\\s-]*"
                        elif len(sh) == 1:
                            shapes[sh] = f"(?i)^{sh}[\\s-]*"
                        else:
                            shapes[sh] = sh.lower()

                type_val = ""
                if type_col:
                    tc_idx = headers.index(type_col)
                    t_counts: Counter[str] = Counter()
                    for row in sample:
                        if tc_idx < len(row) and row[tc_idx]:
                            v = str(row[tc_idx]).strip()
                            if v and v.lower() not in ("no", "none", "false", "0"):
                                t_counts[v] += 1
                    if t_counts:
                        type_val = t_counts.most_common(1)[0][0]

                extra = {
                    "type_column": type_col,
                    "type_value": type_val or "",
                    "shape_column": shape_col,
                    "shapes": shapes,
                    "thickness_column": thick_col,
                    "length_column": len_col,
                    "dims": sorted_dims,
                }
                extra = {k: v for k, v in extra.items() if v is not None}
                cols_to_consume = [c for c in [*sorted_dims, shape_col, thick_col, len_col, type_col] if c]
                consumed.update(cols_to_consume)
                specs.append(ColumnSpec(name="section", kind="section", extra=extra))
                return specs, consumed

    # 2. Якщо індексованих слотів немає, але є тривимірні габарити (товщина, ширина, довжина)
    thick_col = next(
        (h for h in headers if re.search(r"(?:^|[^\w])(thickness|товщин\w*)(?:[^\w]|$)", h, re.I)),
        None,
    )
    width_col = next(
        (h for h in headers if re.search(r"(?:^|[^\w])(width|ширин\w*)(?:[^\w]|$)", h, re.I)),
        None,
    )
    len_col = next(
        (
            h
            for h in headers
            if re.search(r"(?:^|[^\w])(length|довжин\w*)(?:[^\w]|$)", h, re.I)
            and not re.search(r"r\.?m|погон", h, re.I)
        ),
        None,
    )
    if thick_col and width_col and len_col:
        extra = {
            "thickness": thick_col,
            "width": width_col,
            "length": len_col,
            "thickness_range": [10, 400],
            "width_range": [100, 2000],
            "length_range": [200, 20000],
        }
        consumed.update([thick_col, width_col, len_col])
        specs.append(ColumnSpec(name="dims", kind="dims", extra=extra))
        return specs, consumed

    return specs, consumed


def _heuristic_schema_proposal(
    headers: list[str], sample: list[list[Any]], sheet_name: Any
) -> MarketSchemaProposal:
    """Евристичний фолбек без LLM. Опис/код/keep — з канонічного шаблону ПДВ або митниці."""
    from adn.read import guess_description, guess_hs

    src = resolve_source(headers)
    desc = src.description or guess_description(headers, sample) or (headers[0] if headers else "Опис")
    hs = src.hs_code or guess_hs(headers)
    keep = list(src.keep) if src.kind != "unknown" else []

    composite_specs, consumed = _detect_composite_section_or_dims(headers, sample)
    fields = list(composite_specs)

    for h in headers:
        if h in {desc, hs} or h in keep or h in consumed:
            continue
        hl = h.lower()
        if RAW_RX.search(h.strip()):
            if src.kind == "unknown":
                keep.append(h)
            continue

        # Збираємо непорожні значення з вибірки рядків для аналізу типів даних
        col_idx = headers.index(h)
        vals = [
            row[col_idx]
            for row in sample
            if col_idx < len(row) and row[col_idx] is not None and str(row[col_idx]).strip() != ""
        ]

        # 1. Загальноприйняті позначення торгової марки (міжнародні бізнес-стандарти)
        if any(b in hl for b in ("тм", "бренд", "brand", "subbrand", "виробник", "trademark", "make")):
            fields.append(ColumnSpec(name=h, kind="brand"))
            continue

        # 2. Числові вимірники фізичних величин СІ (маса, розміри, об'єм тощо)
        numeric_count = sum(1 for v in vals if _is_numeric(v))
        if vals and (numeric_count / len(vals)) >= 0.75:
            fields.append(ColumnSpec(name=h, kind=_infer_measure_kind(h)))
            continue

        # 3. Категоріальні поля (невелика кількість унікальних значень)
        unique_vals = {str(v).strip() for v in vals}
        if 0 < len(unique_vals) <= 15:
            fields.append(ColumnSpec(name=h, kind="values"))
        else:
            fields.append(ColumnSpec(name=h, kind="text"))

    return MarketSchemaProposal(
        title="Новий ринок",
        sheet=sheet_name,
        description=desc,
        hs_code=hs,
        keep=keep,
        fields=fields,
    )


def bootstrap_raw_dataset(
    path: Path,
    sheet: Any,
    description: str,
    hs_code: str | None,
    keep: list[str],
    sample_descriptions: list[str],
    llm: Any = None,
    split: bool | None = None,
    canonical_keep: bool = False,
    fields_hint: list[str] | None = None,
    scope_prompt: str | None = None,
    include_override: str | None = None,
    exclude_override: str | None = None,
) -> MarketBootstrapData:
    """Створює конфігурацію ринку для сирого файлу (без розмітки аналітика)."""
    from adn.read import _index_headers, _sheet_rows

    all_headers = [description, *keep]
    if hs_code:
        all_headers.append(hs_code)
    is_customs = is_customs_source(all_headers, description) if split is None else split
    from_template = canonical_keep or detect_source_kind(all_headers) != "unknown"

    selected_hs: list[str] = []
    warnings: list[str] = []
    rows_scanned = 0
    raw_descriptions: list[str] = []
    raw_rows_meta: list[tuple[str, str | None]] = []

    try:
        _name, data = _sheet_rows(path, sheet)
    except Exception:  # noqa: BLE001
        data = []

    if data:
        headers = list(data[0])
        pos = _index_headers(headers)
        desc_idx = pos.get(description)
        hs_idx = pos.get(hs_code) if hs_code else None

        for raw in data[1:1500]:
            if raw is None:
                continue
            row = list(raw) if not isinstance(raw, list) else raw
            rows_scanned += 1
            d_val = ""
            if desc_idx is not None and desc_idx < len(row):
                val = row[desc_idx]
                if val is not None and str(val).strip():
                    d_val = str(val).strip()
                    raw_descriptions.append(d_val)
            h_val = None
            if hs_idx is not None and hs_idx < len(row):
                raw_h = row[hs_idx]
                if raw_h is not None:
                    h_val = str(raw_h)
            raw_rows_meta.append((d_val, h_val))

    if not raw_descriptions and sample_descriptions:
        raw_descriptions = list(sample_descriptions)

    # 0. Попереднє синтаксичне виявлення композитної геометрії (section / dims)
    comp = _detect_composite_raw_field(raw_descriptions)

    # 1. Визначення межі ринку (scope: title, include, exclude)
    title, include_hint, exclude_hint = resolve_raw_market_scope(
        raw_descriptions,
        scope_prompt=scope_prompt,
        include_override=include_override,
        exclude_override=exclude_override,
        llm=llm,
    )
    if not (scope_prompt or include_override) and comp and comp.kind == "section":
        include_hint = _composite_section_include(comp)
        type_v = comp.extra.get("type_value")
        if type_v and title in {"", "Новий ринок"}:
            title = str(type_v).capitalize()

    # 2. Фільтрація описів та рядків за межею ринку
    target_descriptions = raw_descriptions
    is_scoped = bool(scope_prompt or include_override)
    inc_rx = None
    exc_rx = None
    if include_hint:
        try:
            inc_rx = re.compile(include_hint, re.I)
            exc_rx = re.compile(exclude_hint, re.I) if exclude_hint else None
            scoped = [
                d for d in raw_descriptions
                if inc_rx.search(d) and (not exc_rx or not exc_rx.search(d))
            ]
            if len(scoped) >= 3 or is_scoped:
                target_descriptions = scoped or raw_descriptions
        except re.error:
            pass

    # 3. Підрахунок частот кодів УКТЗЕД для цільових рядків
    hs_counter: Counter[str] = Counter()
    for d_val, h_val in raw_rows_meta:
        if h_val:
            if is_scoped and inc_rx and (not inc_rx.search(d_val) or (exc_rx and exc_rx.search(d_val))):
                continue
            hs_clean = re.sub(r"\D", "", h_val.split(".")[0])
            if len(hs_clean) >= 4:
                pref = hs_clean[:6] if len(hs_clean) >= 6 else hs_clean[:4]
                hs_counter[pref] += 1

    if hs_counter:
        selected_hs, hs_warn = select_hs_prefixes(hs_counter)
        if hs_warn:
            warnings.append(hs_warn)

    # 4. Кластеризація зібраних цільових описів
    texts: dict[str, TextStat] = {}
    for d in target_descriptions:
        add_text(texts, d)
    clusters = build_clusters(texts)
    top_clusters = clusters[:50]
    cluster_reps = [cl.representative for cl in top_clusters] or target_descriptions

    # 5. Пропозиція полів схеми (гібридно: офлайн-база + LLM refinement)
    _prop_title, _prop_inc, fields = propose_raw_fields_with_llm(
        cluster_reps,
        llm=llm,
        fields_hint=fields_hint,
        comp=comp,
    )
    if not is_scoped:
        if _prop_title and _prop_title != "Новий ринок":
            title = _prop_title
        if comp and comp.kind == "section":
            include_hint = _composite_section_include(comp)
        elif _prop_inc and not _is_overfitted_include(_prop_inc):
            offline_hits = _pattern_match_count(include_hint, raw_descriptions)
            llm_hits = _pattern_match_count(_prop_inc, raw_descriptions)
            if offline_hits <= 0 or llm_hits >= int(offline_hits * 0.75):
                include_hint = _prop_inc

    # 6. Гарантоване очищення та застосування композитних полів
    if comp:
        fields = _clean_duplicate_section_fields(fields, comp)

    # 7. Узгодження кодів УКТЗЕД з фінальним include_hint
    if include_hint:
        try:
            final_inc_rx = re.compile(include_hint, re.I)
            final_exc_rx = re.compile(exclude_hint, re.I) if exclude_hint else None
            scoped_hs: Counter[str] = Counter()
            for d_val, h_val in raw_rows_meta:
                if h_val and final_inc_rx.search(d_val) and (not final_exc_rx or not final_exc_rx.search(d_val)):
                    hs_clean = re.sub(r"\D", "", h_val.split(".")[0])
                    if len(hs_clean) >= 4:
                        pref = hs_clean[:6] if len(hs_clean) >= 6 else hs_clean[:4]
                        scoped_hs[pref] += 1
            if scoped_hs:
                re_hs, re_warn = select_hs_prefixes(scoped_hs)
                if re_hs:
                    selected_hs = re_hs
                    if re_warn and re_warn not in warnings:
                        warnings.append(re_warn)
        except re.error:
            pass

    brand_stops = _collect_brand_stop_words(
        title=title,
        fields=fields,
        exclude=exclude_hint,
    )

    if llm and getattr(llm, "name", None) not in {"none", "noop", None}:
        # 1. Аліаси брендів (known) з кандидатів LLM та синтаксису описів
        for f in fields:
            if f.kind == "brand":
                cands = f.extra.get("candidates") or f.extra.get("candidate_brands") or []
                known_brands: dict[str, list[str]] = {}
                for cand in cands:
                    b_str = str(cand).strip()
                    if len(b_str) < 2 or b_str.lower() in brand_stops:
                        continue
                    aliases = [b_str]
                    trans_lat = _translit_to_lat(b_str)
                    if trans_lat and trans_lat.lower() != b_str.lower() and any(trans_lat.lower() in d.lower() for d in raw_descriptions):
                        aliases.append(trans_lat.title())
                    known_brands[b_str] = list(dict.fromkeys(aliases))
                f.known = known_brands

        # 2. Псевдорозмітка топ-кластерів та індукція keywords для категорій kind: values
        values_fields = [f for f in fields if f.kind == "values" and f.values]
        if values_fields and top_clusters:
            clusters_to_label = top_clusters[:35]
            items_lines = [f"id={i}: {cl.representative}" for i, cl in enumerate(clusters_to_label)]
            spec_lines = [f"- {f.name}: одне зі значень {f.values}" for f in values_fields]
            label_prompt = RAW_PSEUDO_LABEL_PROMPT.format(
                spec="\n".join(spec_lines),
                items="\n".join(items_lines),
            )
            label_resp = _call_llm_json(llm, label_prompt)
            if label_resp and isinstance(label_resp, dict):
                for vf in values_fields:
                    pairs: list[tuple[str, str, str]] = []
                    for i, cl in enumerate(clusters_to_label):
                        item_label = label_resp.get(str(i)) or label_resp.get(i)
                        if isinstance(item_label, dict):
                            val_str = str(item_label.get(vf.name) or "").strip()
                            matched = next((v for v in vf.values if v.casefold() == val_str.casefold()), None)
                            if matched:
                                weight = max(1, min(cl.count, 50))
                                for _ in range(weight):
                                    pairs.append((cl.representative, matched, ""))
                    if pairs:
                        kw_res = induce_value_keywords(pairs)
                        vf.keywords = kw_res.keywords
                        vf.default = kw_res.default
                        vf.keyword_note = kw_res.note
                        if kw_res.warning:
                            warnings.append(f"{vf.name}: {kw_res.warning}")

    if from_template:
        short_keep, omitted = list(keep), []
    else:
        short_keep, omitted = select_keep_columns(keep)
    proposal = MarketSchemaProposal(
        title=title,
        sheet=sheet,
        description=description,
        hs_code=hs_code,
        keep=short_keep,
        fields=[ColumnSpec(name=f.name, kind=f.kind, extra=f.extra) for f in fields],
    )
    return MarketBootstrapData(
        proposal=proposal,
        hs_codes=selected_hs,
        fields=fields,
        rows_scanned=rows_scanned,
        positive_rows=0,
        split=is_customs,
        include=include_hint,
        exclude=exclude_hint,
        mode="raw",
        keep_omitted=omitted,
        warnings=warnings,
    )


_LABEL_INCLUDE_MIN_SHARE = 0.02  # слово має траплятись щонайменше у 2% розмічених рядків
_LABEL_INCLUDE_PRECISION = 0.85  # і майже не траплятись у нерозмічених
_LABEL_INCLUDE_TARGET_RECALL = 0.95
_LABEL_INCLUDE_MAX_TERMS = 8
_GOLD_FULL_LABEL_SHARE = 0.75  # частка заповнених колонок розмітки, щоб рядок вважався цільовим


def _desc_token_keys(desc: str) -> dict[str, str]:
    """Ключ (fold) → поверхнева форма для значущих слів опису."""
    out: dict[str, str] = {}
    for m in _INCLUDE_WORD.finditer(str(desc).lower()):
        tok = m.group(0)
        if _INCLUDE_UNIT.match(tok) or tok in _INCLUDE_STOP:
            continue
        key = fold(tok)
        if len(key) >= 4:
            out.setdefault(key, tok)
    return out


def _hs_prefix(value: Any) -> str:
    """Префікс коду УКТЗЕД (6 або 4 цифри) або порожній рядок."""
    if value is None:
        return ""
    digits = re.sub(r"\D", "", str(value).split(".")[0])
    if len(digits) < 4:
        return ""
    return digits[:6] if len(digits) >= 6 else digits[:4]


def _match_share(rx: re.Pattern[str], descs: Counter[str]) -> float:
    total = sum(descs.values())
    if total == 0:
        return 0.0
    return sum(c for d, c in descs.items() if rx.search(d)) / total


def include_from_value_keywords(
    fields: list[InitializedField],
    labeled: Counter[str],
    rest: Counter[str],
    min_recall: float = 0.9,
) -> tuple[str, str] | None:
    """include зі слів поля категорій, яке найповніше покриває розмічені описи.

    Слова values-полів уже виведені з даних: вони розрізняють значення між собою.
    Для поля, чиї слова разом покривають майже всі розмічені описи, їх об'єднання
    і є описом «про що ринок». Повертає (include, назва поля) або None.
    """
    n_lab = sum(labeled.values())
    if n_lab == 0:
        return None
    scored: list[tuple[float, float, str, str]] = []
    for f in fields:
        if f.kind != "values" or not f.keywords:
            continue
        pattern = "|".join(p for p in f.keywords.values() if p)
        try:
            rx = re.compile(pattern, re.I)
        except re.error:
            continue
        scored.append((_match_share(rx, labeled), _match_share(rx, rest), f.name, pattern))
    if not scored:
        return None
    best_recall = max(s[0] for s in scored)
    if best_recall < min_recall:
        return None
    near_best = [s for s in scored if best_recall - s[0] <= 0.01]
    _recall, _leak, name, pattern = min(near_best, key=lambda s: (s[1], len(s[3])))
    return pattern, name


def refine_include_with_llm(
    llm: Any,
    field: InitializedField,
    current: str,
    labeled: Counter[str],
    rest: Counter[str],
    max_stems: int = 16,
) -> tuple[str, str | None]:
    """LLM розширює include формами слів і синонімами. Кожен фрагмент перевіряється даними.

    Фрагмент залишається, лише якщо трапляється в цільових описах і не потрапляє
    переважно в нецільові. Результат приймається, коли не гірший за поточний за охопленням.
    Повертає (include, попередження або None).
    """
    try:
        cur_rx = re.compile(current, re.I)
    except re.error:
        return current, None
    missed = [d for d, _c in labeled.most_common(5000) if not cur_rx.search(d)][:12]
    hits = [d for d, _c in labeled.most_common(200) if cur_rx.search(d)][:8]
    negatives = [d for d, _c in rest.most_common(10)]
    negatives_section = ""
    if negatives:
        negatives_section = (
            "\nНецільові описи (у межах тих самих кодів, їх потрапляти в межу не повинно):\n"
            + _format_sample_descriptions(negatives)
            + "\n"
        )
    prompt = GOLD_INCLUDE_PROMPT.format(
        field=field.name,
        values=json.dumps(field.values[:12], ensure_ascii=False),
        current=current,
        missed=_format_sample_descriptions(missed) if missed else "(немає)",
        hits=_format_sample_descriptions(hits),
        negatives_section=negatives_section,
    )
    data = _call_llm_json(llm, prompt)
    stems = data.get("stems") if isinstance(data, dict) else None
    if not isinstance(stems, list):
        return current, "LLM не повернув основи для include — лишено виведене з даних"

    n_lab = sum(labeled.values())
    verified: list[str] = []
    for item in stems:
        frag = str(item).strip()
        if not frag or "|" in frag or "(" in frag or frag in verified:
            continue
        try:
            rx = re.compile(frag, re.I)
        except re.error:
            continue
        hit_lab = sum(c for d, c in labeled.items() if rx.search(d))
        hit_rest = sum(c for d, c in rest.items() if rx.search(d))
        if hit_lab == 0 or hit_lab / n_lab < 0.001:
            continue
        if hit_rest / (hit_lab + hit_rest) > 0.3:
            continue
        verified.append(frag)
        if len(verified) >= max_stems:
            break
    if not verified:
        return current, "жоден фрагмент LLM не підтверджено даними — лишено виведене з даних"

    candidate = "|".join(verified)
    cand_rx = re.compile(candidate, re.I)
    if _match_share(cand_rx, labeled) < _match_share(cur_rx, labeled):
        candidate = "|".join([*verified, *(p for p in current.split("|") if p not in verified)])
    return candidate, None


def learn_include_from_labels(
    labeled: Counter[str],
    unlabeled: Counter[str],
    max_terms: int = _LABEL_INCLUDE_MAX_TERMS,
    skip_keys: set[str] | None = None,
) -> tuple[str, str | None]:
    """Виводить include з пари «розмічені / нерозмічені описи» еталону.

    Слово потрапляє в шаблон, якщо воно часте серед розмічених рядків і майже не
    трапляється серед нерозмічених. Слова добираються жадібно, поки не покриють
    майже всі розмічені описи. Лічильники — «опис → кількість рядків».
    Повертає (include, попередження або None).
    """
    n_lab = sum(labeled.values())
    n_unl = sum(unlabeled.values())
    if n_lab == 0:
        return "", None

    lab_keys: list[tuple[dict[str, str], int]] = []
    df_lab: Counter[str] = Counter()
    surface: dict[str, Counter[str]] = {}
    skip = skip_keys or set()
    for desc, cnt in labeled.items():
        keys = {k: t for k, t in _desc_token_keys(desc).items() if k not in skip}
        lab_keys.append((keys, cnt))
        for key, tok in keys.items():
            df_lab[key] += cnt
            surface.setdefault(key, Counter())[tok] += cnt

    if n_unl == 0:
        _title, inc = draft_title_and_include(list(labeled)[:2000])
        return inc, None

    df_unl: Counter[str] = Counter()
    for desc, cnt in unlabeled.items():
        for key in _desc_token_keys(desc):
            if key in df_lab:
                df_unl[key] += cnt

    candidates = {
        key
        for key, c in df_lab.items()
        if c / n_lab >= _LABEL_INCLUDE_MIN_SHARE
        and c / (c + df_unl.get(key, 0)) >= _LABEL_INCLUDE_PRECISION
    }
    if not candidates:
        return "", "не знайдено слів, що відрізняють розмічені рядки від нерозмічених — задайте --prompt або --include"

    chosen: list[str] = []
    uncovered = list(lab_keys)
    covered = 0
    while uncovered and len(chosen) < max_terms and candidates:
        best_key, best_gain = None, 0
        for key in candidates:
            gain = sum(cnt for keys, cnt in uncovered if key in keys)
            if gain > best_gain or (gain == best_gain and best_key and key < best_key):
                best_key, best_gain = key, gain
        if best_key is None or best_gain == 0:
            break
        chosen.append(best_key)
        candidates.discard(best_key)
        covered += best_gain
        uncovered = [(keys, cnt) for keys, cnt in uncovered if best_key not in keys]
        if covered / n_lab >= _LABEL_INCLUDE_TARGET_RECALL:
            break

    words = [surface[key].most_common(1)[0][0] for key in chosen]
    include = "|".join(re.escape(w) for w in words)

    warning = None
    try:
        rx = re.compile(include, re.I)
        hit_lab = sum(cnt for desc, cnt in labeled.items() if rx.search(desc))
        hit_unl = sum(cnt for desc, cnt in unlabeled.items() if rx.search(desc))
        recall = hit_lab / n_lab
        leak = hit_unl / n_unl
        if recall < 0.8 or leak > 0.2:
            warning = (
                f"include охоплює {recall:.0%} розмічених і {leak:.0%} нерозмічених рядків — "
                "перевірте або звузьте через --prompt"
            )
    except re.error:
        return "", "не вдалося зібрати include з розмічених рядків"
    return include, warning


def scan_gold_dataset(
    path: Path,
    proposal: MarketSchemaProposal,
    min_brand_count: int = 2,
    llm: Any = None,
    scope_prompt: str | None = None,
    include_override: str | None = None,
    exclude_override: str | None = None,
) -> MarketBootstrapData:
    """Швидко читає таблицю через calamine та наповнює значеннями (бренди, коди, values)."""
    from adn.read import _index_headers, _sheet_rows

    _name, data = _sheet_rows(path, proposal.sheet)
    if not data:
        raise MarketError(f"Файл {path} порожній або аркуш {proposal.sheet} не містить даних")

    headers = list(data[0])
    pos = _index_headers(headers)

    src = resolve_source(headers)
    if src.kind != "unknown":
        is_customs = src.split
    else:
        all_headers = [proposal.description, *proposal.keep]
        if proposal.hs_code:
            all_headers.append(proposal.hs_code)
        is_customs = is_customs_source(all_headers, proposal.description)

    desc_idx = pos.get(proposal.description)
    hs_idx = pos.get(proposal.hs_code) if proposal.hs_code else None

    field_indices = {f.name: pos[f.name] for f in proposal.fields if f.name in pos}

    primary_field_idx = None
    for f in proposal.fields:
        if f.kind == "brand" and f.name in pos:
            primary_field_idx = pos[f.name]
            break
    if primary_field_idx is None and proposal.fields:
        for f in proposal.fields:
            if f.name in pos:
                primary_field_idx = pos[f.name]
                break
            if f.kind == "section":
                sc = f.extra.get("shape_column") or f.extra.get("type_column")
                if sc and sc in pos:
                    primary_field_idx = pos[sc]
                    break

    hs_counter: Counter[str] = Counter()
    brand_field_names = [f.name for f in proposal.fields if f.kind == "brand" and f.name in field_indices]
    brand_counts_by_field: dict[str, Counter[str]] = {fname: Counter() for fname in brand_field_names}
    brand_texts_by_field: dict[str, dict[str, list[str]]] = {fname: {} for fname in brand_field_names}
    brand_tokens_by_field: dict[str, dict[str, Counter[str]]] = {fname: {} for fname in brand_field_names}
    all_tokens_by_field: dict[str, Counter[str]] = {fname: Counter() for fname in brand_field_names}
    cased_tokens_by_field: dict[str, dict[str, Counter[str]]] = {fname: {} for fname in brand_field_names}

    values_sets: dict[str, Counter[str]] = {
        f.name: Counter() for f in proposal.fields if f.kind == "values" and f.name in field_indices
    }

    rows_scanned = 0
    positives = 0
    # (опис, чи рядок розмічено повністю, префікс УКТЗЕД) → кількість рядків
    desc_rows: Counter[tuple[str, bool, str]] = Counter()
    categorical_indices = [
        field_indices[f.name]
        for f in proposal.fields
        if f.kind in ("brand", "values") and f.name in field_indices
    ]

    for raw in data[1:]:
        if raw is None:
            continue
        row = list(raw) if not isinstance(raw, list) else raw
        rows_scanned += 1

        desc_val = row[desc_idx] if desc_idx is not None and desc_idx < len(row) else None
        desc_str = str(desc_val or "").strip()

        is_positive = False
        if primary_field_idx is not None and primary_field_idx < len(row):
            val = row[primary_field_idx]
            if val is not None and str(val).strip() != "":
                is_positive = True

        row_hs = _hs_prefix(row[hs_idx]) if hs_idx is not None and hs_idx < len(row) else ""

        if desc_str:
            # Цільовий рядок — розмічений повністю. Часткова розмітка (заповнена лише
            # частина колонок) означає, що аналітик віднесе рядок до «решти».
            filled = sum(
                1 for i in categorical_indices
                if i < len(row) and row[i] is not None and str(row[i]).strip() != ""
            )
            is_full = bool(categorical_indices) and filled / len(categorical_indices) >= _GOLD_FULL_LABEL_SHARE
            desc_rows[(desc_str, is_full or (not categorical_indices and is_positive), row_hs)] += 1

        if is_positive:
            positives += 1
            if row_hs:
                hs_counter[row_hs] += 1

        # Збір брендів окремо для кожного brand поля
        for fname in brand_field_names:
            idx = field_indices[fname]
            if idx < len(row):
                b_val = row[idx]
                if b_val is not None:
                    b_str = str(b_val).strip()
                    if b_str:
                        brand_counts_by_field[fname][b_str] += 1
                        if desc_str:
                            b_descs = brand_texts_by_field[fname].setdefault(b_str, [])
                            if len(b_descs) < 100 and desc_str not in b_descs:
                                b_descs.append(desc_str)
                            for w in _words(desc_str):
                                if len(w) >= 3:
                                    wl = w.lower()
                                    brand_tokens_by_field[fname].setdefault(b_str, Counter())[wl] += 1
                                    all_tokens_by_field[fname][wl] += 1
                                    cased_tokens_by_field[fname].setdefault(wl, Counter())[w] += 1

        # Збір категорій
        for f in proposal.fields:
            if f.kind == "values" and f.name in field_indices:
                idx = field_indices[f.name]
                if idx < len(row):
                    v_val = row[idx]
                    if v_val is not None:
                        v_str = str(v_val).strip()
                        if v_str:
                            values_sets[f.name][v_str] += 1

    # Відбір префіксів УКТЗЕД з кумулятивним покриттям >= 99%
    selected_hs = []
    if hs_counter and positives > 0:
        total_hs = sum(hs_counter.values())
        cum = 0
        for code, cnt in hs_counter.most_common():
            selected_hs.append(code)
            cum += cnt
            if cum / total_hs >= 0.99 or len(selected_hs) >= 10:
                break

    # Обробка брендів та їхніх аліасів для кожного brand поля
    cat_words = [
        w
        for cat_counter in values_sets.values()
        for cat_name in cat_counter
        for w in _words(cat_name)
        if len(w) >= 3
    ]
    brand_stops = _collect_brand_stop_words(
        title=proposal.title,
        fields=proposal.fields,
        extra_stops=cat_words,
    )

    field_brand_known: dict[str, dict[str, list[str]]] = {}
    for fname in brand_field_names:
        b_counts = brand_counts_by_field[fname]
        b_texts = brand_texts_by_field[fname]
        b_tokens = brand_tokens_by_field[fname]
        all_toks = all_tokens_by_field[fname]
        cased_toks = cased_tokens_by_field[fname]

        brand_known: dict[str, list[str]] = {}
        llm_batch_data: list[dict[str, Any]] = []

        for brand, sample_descs in b_texts.items():
            cnt = b_counts[brand]
            if cnt < min_brand_count and len(b_counts) > 20:
                continue

            aliases: set[str] = {brand}
            for desc in sample_descs:
                alias = extract_alias(desc, brand, cutoff=0.86, known_aliases=list(aliases))
                if alias and alias.lower() not in brand_stops:
                    # Для багатослівного бренду не дозволяємо одне слово
                    if len(_words(brand)) > 1 and len(_words(alias)) == 1:
                        pass
                    else:
                        aliases.add(alias)
                for w in _words(desc):
                    if len(w) >= 3 and w.lower() not in brand_stops and _words_match_brand(w, brand):
                        aliases.add(w)

            # Статистичний відбір специфічних токенів (лінійки / суббренди)
            candidates: list[str] = []
            for tok_lower, count_for_brand in b_tokens.get(brand, Counter()).most_common(25):
                if tok_lower in brand_stops or _INCLUDE_UNIT.search(tok_lower):
                    continue
                total_cnt = all_toks.get(tok_lower, 0)
                if total_cnt == 0:
                    continue
                spec = count_for_brand / total_cnt
                cased_variants = cased_toks.get(tok_lower, Counter())
                if not cased_variants:
                    continue
                best_cased = cased_variants.most_common(1)[0][0]

                if (
                    (best_cased[0].isupper() or best_cased.isupper())
                    and len(best_cased) >= 3
                    and spec >= 0.85
                    and count_for_brand >= 3
                ):
                    candidates.append(best_cased)

            brand_known[brand] = sorted(aliases, key=lambda a: (-len(a), a))

            if llm and getattr(llm, "name", None) not in {"none", "noop", None}:
                llm_batch_data.append({
                    "brand": brand,
                    "aliases": list(aliases),
                    "candidates": candidates[:8],
                    "samples": sample_descs[:3],
                })

        # Пакетне уточнення аліасів через LLM (якщо прапорець --llm передано)
        if llm_batch_data:
            refined = refine_gold_aliases_with_llm(llm_batch_data, llm=llm, stop_words=brand_stops)
            for brand, extra_aliases in refined.items():
                if brand in brand_known:
                    cur_set = set(brand_known[brand])
                    for ea in extra_aliases:
                        cur_set.add(ea)
                    brand_known[brand] = sorted(cur_set, key=lambda a: (-len(a), a))

        field_brand_known[fname] = brand_known

    learned_values = _learn_value_keywords(data, proposal, desc_idx, field_indices, llm=llm)
    keyword_warnings = [
        f"{name}: {res.warning}" for name, res in learned_values.items() if res.warning
    ]

    # Складання наповнених полів
    initialized_fields = []
    for f in proposal.fields:
        if f.kind == "brand":
            fname = f.name
            b_counts = brand_counts_by_field.get(fname, Counter())
            known_for_field = field_brand_known.get(fname, {})
            sorted_known = {
                b: known_for_field[b]
                for b in sorted(
                    known_for_field,
                    key=lambda x: -b_counts.get(x, 0),
                )
            }
            initialized_fields.append(
                InitializedField(name=f.name, kind=f.kind, known=sorted_known, extra=f.extra)
            )
        elif f.kind == "values":
            common_vals = [
                v for v, _cnt in values_sets.get(f.name, Counter()).most_common()
            ]
            learned = learned_values.get(f.name)
            initialized_fields.append(
                InitializedField(
                    name=f.name,
                    kind=f.kind,
                    values=common_vals,
                    keywords=dict(learned.keywords) if learned else {},
                    default=learned.default if learned else None,
                    keyword_note=learned.note if learned else "",
                )
            )
        else:
            if f.kind == "section":
                shape_col = f.extra.get("shape_column")
                if shape_col and shape_col in pos:
                    sc_idx = pos[shape_col]
                    all_shapes = set()
                    for raw in data[1:]:
                        if raw and sc_idx < len(raw) and raw[sc_idx]:
                            sv = str(raw[sc_idx]).strip()
                            if sv and sv.lower() not in ("no", "none", "false", "0"):
                                all_shapes.add(sv)
                    shapes_dict = dict(f.extra.get("shapes") or {})
                    for sh in sorted(all_shapes):
                        if sh not in shapes_dict:
                            if len(sh) == 1 and sh.lower() in ("c", "с"):
                                shapes_dict[sh] = "(?i)^[cс][\\s-]*"
                            elif len(sh) == 1:
                                shapes_dict[sh] = f"(?i)^{sh}[\\s-]*"
                            else:
                                shapes_dict[sh] = sh.lower()
                    f.extra["shapes"] = shapes_dict

                type_col = f.extra.get("type_column")
                if type_col and type_col in pos:
                    tc_idx = pos[type_col]
                    type_counter: Counter[str] = Counter()
                    for raw in data[1:]:
                        if raw and tc_idx < len(raw) and raw[tc_idx]:
                            tv = str(raw[tc_idx]).strip()
                            if tv and tv.lower() not in ("no", "none", "false", "0"):
                                type_counter[tv] += 1
                    if type_counter:
                        f.extra["type_value"] = type_counter.most_common(1)[0][0]

            initialized_fields.append(
                InitializedField(name=f.name, kind=f.kind, extra=f.extra)
            )

    # Межа ринку: фокус користувача, інакше слова, що відрізняють розмічені рядки від решти
    scope_warnings: list[str] = []
    include_note = ""
    labeled_descs: Counter[str] = Counter()
    rest_descs: Counter[str] = Counter()
    for (desc, is_full, row_hs), cnt in desc_rows.items():
        (labeled_descs if is_full else rest_descs)[desc] += cnt
    # Нецільові рядки, що все одно проходять фільтр за кодом: саме їх include має відсіяти
    in_scope_rest: Counter[str] = Counter()
    if selected_hs:
        for (desc, is_full, row_hs), cnt in desc_rows.items():
            if is_full or not row_hs:
                continue
            if any(row_hs.startswith(code) or code.startswith(row_hs) for code in selected_hs):
                in_scope_rest[desc] += cnt
    rest_for_scope = in_scope_rest if selected_hs else rest_descs

    if include_override is not None or (scope_prompt and scope_prompt.strip()):
        focus_sample = [d for d, _c in labeled_descs.most_common(2000)] or [
            d for d, _c in rest_descs.most_common(2000)
        ]
        _t, include_hint, exclude_hint = resolve_raw_market_scope(
            focus_sample,
            scope_prompt=scope_prompt,
            include_override=include_override,
            exclude_override=exclude_override,
            llm=llm,
        )
    else:
        exclude_hint = (exclude_override or "").strip()
        from_values = include_from_value_keywords(initialized_fields, labeled_descs, rest_for_scope)
        if from_values:
            include_hint, source_field = from_values
            include_note = f"слова поля {source_field}, виведені з розмітки еталону"
            if llm and getattr(llm, "name", None) not in {"none", "noop", None}:
                src_field = next(f for f in initialized_fields if f.name == source_field)
                refined, refine_warning = refine_include_with_llm(
                    llm, src_field, include_hint, labeled_descs, rest_for_scope
                )
                if refined != include_hint:
                    include_hint = refined
                    include_note += ", розширені LLM і перевірені на даних"
                if refine_warning:
                    scope_warnings.append(refine_warning)
        else:
            brand_keys = {
                fold(w)
                for f in initialized_fields
                if f.kind == "brand"
                for aliases in f.known.values()
                for alias in aliases
                for w in _words(alias)
            }
            include_hint, inc_warning = learn_include_from_labels(
                labeled_descs, rest_for_scope, skip_keys=brand_keys
            )
            include_note = "частіші слова повністю розмічених рядків"
            if inc_warning:
                scope_warnings.append(inc_warning)
        if include_hint:
            try:
                rx = re.compile(include_hint, re.I)
                recall = _match_share(rx, labeled_descs)
                leak = _match_share(rx, rest_for_scope)
                if recall < 0.9 or leak > 0.2:
                    scope_warnings.append(
                        f"include охоплює {recall:.0%} розмічених і {leak:.0%} нецільових рядків у межах кодів — "
                        "перевірте або звузьте через --prompt"
                    )
            except re.error:
                scope_warnings.append("include не компілюється — виправте вручну")

    return MarketBootstrapData(
        proposal=proposal,
        hs_codes=selected_hs,
        fields=initialized_fields,
        rows_scanned=rows_scanned,
        positive_rows=positives,
        split=is_customs,
        include=include_hint,
        exclude=exclude_hint,
        include_note=include_note,
        mode="gold",
        warnings=[*scope_warnings, *keyword_warnings],
    )


def dump_market_yaml(data: MarketBootstrapData) -> str:
    """Генерує чистий, лаконічний YAML ринку з коментарями."""
    p = data.proposal
    sheet_val = json.dumps(p.sheet, ensure_ascii=False)
    desc_val = json.dumps(p.description, ensure_ascii=False)
    hs_val = json.dumps(p.hs_code, ensure_ascii=False) if p.hs_code else "null"

    lines = [
        f"title: {p.title}",
        "input:",
        f"  sheet: {sheet_val}",
        f"  description: {desc_val}",
        f"  hs_code: {hs_val}",
    ]

    if p.keep:
        lines.append("  keep:")
        for k in p.keep:
            lines.append(f"    - {json.dumps(k, ensure_ascii=False)}")
    else:
        lines.append("  keep: []")
    if data.keep_omitted:
        preview = ", ".join(data.keep_omitted[:4])
        extra = "…" if len(data.keep_omitted) > 4 else ""
        lines.append(
            f"  # пропущено з keep ({len(data.keep_omitted)}): {preview}{extra}"
        )

    lines.append("market:")
    if data.hs_codes:
        lines.append("  hs_codes:")
        for code in data.hs_codes:
            lines.append(f'    - "{code}"')
    else:
        lines.append("  hs_codes: []")

    inc_val = json.dumps(data.include, ensure_ascii=False) if data.include else '""'
    if not data.include:
        comment = "  # порожній include: parse не відсіє за словами опису"
    elif data.mode == "raw":
        comment = "  # чернетка з описів — перевірте перед parse"
    else:
        note = data.include_note or "виведено з розмічених рядків еталону"
        comment = f"  # {note} — перевірте перед parse"
    lines.append(f"  include: {inc_val}{comment}")
    exc_val = json.dumps(data.exclude, ensure_ascii=False) if getattr(data, "exclude", None) else '""'
    lines.append(f"  exclude: {exc_val}")

    if data.split:
        lines.append("split: true")
    else:
        lines.append("split: false")

    lines.append("fields:")

    for f in data.fields:
        if re.match(r"^[a-zA-Z0-9_-]+$", f.name):
            field_key = f.name
        else:
            field_key = json.dumps(f.name, ensure_ascii=False)
        lines.append(f"  {field_key}:")
        if f.kind == "brand":
            lines.append("    kind: brand")
            if f.extra.get("stop_words"):
                sw_str = json.dumps(f.extra["stop_words"], ensure_ascii=False)
                lines.append(f"    stop_words: {sw_str}")
            elif f.extra.get("ignore"):
                ign_str = json.dumps(f.extra["ignore"], ensure_ascii=False)
                lines.append(f"    ignore: {ign_str}")
            if f.known:
                lines.append("    known:")
                for b, aliases in f.known.items():
                    b_str = json.dumps(b, ensure_ascii=False)
                    al_str = json.dumps(aliases, ensure_ascii=False)
                    lines.append(f"      {b_str}: {al_str}")
            else:
                lines.append("    known: {}")
        elif f.kind == "values":
            v_str = json.dumps(f.values, ensure_ascii=False)
            lines.append(f"    values: {v_str}")
            if f.default not in (None, ""):
                lines.append(f"    default: {json.dumps(f.default, ensure_ascii=False)}")
            if f.keywords:
                lines.append("    keywords:")
                for val, pat in f.keywords.items():
                    val_s = json.dumps(val, ensure_ascii=False)
                    pat_s = json.dumps(pat, ensure_ascii=False)
                    lines.append(f"      {val_s}: {pat_s}")
        elif f.kind in MEASURE_KINDS:
            lines.append(f"    kind: {f.kind}")
            if f.extra:
                for ek, ev in f.extra.items():
                    if isinstance(ev, dict):
                        lines.append(f"    {ek}:")
                        for sub_k, sub_v in ev.items():
                            sub_k_str = (
                                str(sub_k)
                                if re.match(r"^[a-zA-Z0-9_а-яА-ЯіІїЇєЄ-]+$", str(sub_k))
                                else json.dumps(str(sub_k), ensure_ascii=False)
                            )
                            sub_v_str = json.dumps(str(sub_v), ensure_ascii=False)
                            lines.append(f"      {sub_k_str}: {sub_v_str}")
                    elif isinstance(ev, list):
                        lines.append(f"    {ek}:")
                        for item in ev:
                            item_str = json.dumps(str(item), ensure_ascii=False)
                            lines.append(f"      - {item_str}")
                    else:
                        ev_str = json.dumps(ev, ensure_ascii=False) if isinstance(ev, str) else str(ev)
                        lines.append(f"    {ek}: {ev_str}")
        else:
            lines.append("    kind: text")

    lines.append("")
    return "\n".join(lines)
