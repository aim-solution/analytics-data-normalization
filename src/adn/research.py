"""research: припущення для характеристик, які правила й модель парсингу не визначили.

Після parse невирішені описи групуються моделлю за спільними ознаками (той самий товар чи лінійка
виробника) — один пошук у вебі (Google Search grounding) на групу, а не на опис. Опис, у якому
parse не знайшов жодної характеристики, у групування не йде: шукати немає за чим. Модель також
вирішує, які з відсутніх характеристик пошук за групою може встановити, — інші не шукаються.

Результат — `research.yml` (групи, їхні описи й значення з обґрунтуванням і джерелами). Аркуш
Catalog показує рядок на групу × характеристику; робочий аркуш тягне значення формулами.
Рушій не знає ринку: що шукати, які значення дозволені, як групувати — вирішує модель за конфігом."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import polars as pl

from adn.config import FieldSpec, MarketConfig
from adn.engine import Catalog, ClipMode, Ledger, clip
from adn.llm import LLMClient, ResearchFindings, ResearchSource
from adn.parsing import checked_value, measure_format, measure_number, measure_unit, normalize_value
from adn.prompts import (
    group_prompt,
    group_system,
    research_format_prompt,
    research_format_system,
    research_prompt,
    research_system,
)
from adn.rules import EMPTY_VALUE, PatternError, _atomic_write, _locked, _read_yaml, row_key
from adn.schemas import GroupAnswer, ResearchAnswer, ResponseError, parse_answer
from adn.tables import CatalogSheet

RESEARCH_FILE = "research.yml"
CATALOG_SHEET = "Catalog"

# Колонки аркуша Catalog. Видимі — для аналітика; редагується лише «значення».
SUBJECT_COLUMN = "товар"
FIELD_COLUMN = "характеристика"
VALUE_COLUMN = "значення"
LOOKUP_COLUMN = "lookup"  # «група|характеристика»: за ним формула аркуша даних знаходить значення
# Значення, яке ADN записав у «значення»: правка аналітика — це «значення», що від нього відрізняється.
# Так Catalog, старіший за research.yml (збій, --fresh), не читається як правки.
WRITTEN_COLUMN = "adn_value"
ORIGIN_COLUMN = "origin"
CATALOG_HEADER = [
    SUBJECT_COLUMN,
    FIELD_COLUMN,
    VALUE_COLUMN,
    "одиниця",
    "впевненість",
    "рядків",
    "приклад опису",
    "обґрунтування",
    "джерело",
    "посилання",
    LOOKUP_COLUMN,
    WRITTEN_COLUMN,
    ORIGIN_COLUMN,
]
_HIDDEN = (LOOKUP_COLUMN, WRITTEN_COLUMN, ORIGIN_COLUMN)
_WIDTHS = {
    SUBJECT_COLUMN: 32,
    FIELD_COLUMN: 16,
    VALUE_COLUMN: 18,
    "одиниця": 9,
    "впевненість": 12,
    "рядків": 8,
    "приклад опису": 60,
    "обґрунтування": 60,
    "джерело": 28,
    "посилання": 40,
}
_WRAP = ("приклад опису", "обґрунтування", "посилання")

ROW_CHARS = 300  # скільки символів опису показати моделі й аналітикові
GROUP_BATCH = 40  # описів в одному виклику групування
EXISTING_SUBJECTS = 150  # скільки наявних груп показати моделі, щоб вона доповнювала їх
MEMBER_EXAMPLES = 3  # описів групи в промпті пошуку
_GROUP_TOKENS_PER_ROW = 40
_GROUP_TOKENS_BASE = 512
_FORMAT_ATTEMPTS = 2  # структура (зірваний JSON чи значення не за форматом) перепитується один раз
RESEARCH_WORKERS = 4  # груп досліджується одночасно (пошук — найдовший виклик)
_NO_ANSWER = "модель не дала відповіді по цій характеристиці"
_NOT_SEARCHABLE = "не досліджувалось: у рядках немає, за чим знайти товар (виробник, марка, модель)"
_NOT_FOR_SUBJECT = "не досліджувалось: пошук за цим товаром не встановить цю характеристику"
_NOT_YET = "ще не досліджено: вичерпано ліміт пошуків (--max-search)"


def group_id(subject: str) -> str:
    """Стабільний ключ групи: та сама назва товару з різних пачок і запусків — одна група."""
    normal = " ".join(subject.casefold().split())
    return hashlib.sha1(normal.encode("utf-8")).hexdigest()[:12]


@dataclass
class ResearchReport:
    groups: int = 0  # груп із невирішеними характеристиками в цьому файлі
    searched: int = 0  # груп, по яких виконано пошук у цьому запуску
    unsearchable: int = 0  # груп, де шукати немає за чим
    skipped: int = 0  # описів без жодної вирішеної характеристики (у групування не йдуть)
    ungrouped: int = 0  # описів, які не вдалося згрупувати (наступний запуск спробує знову)
    found: int = 0  # характеристик зі значенням
    empty: int = 0  # характеристик без значення (модель не знайшла основи)
    failed: int = 0  # груп, де структуру відповіді не вдалося отримати
    budget_hit: bool = False  # пошук зупинено лімітом --max-search
    group_rows: dict[str, int] = field(default_factory=dict)  # група → рядків файлу
    open_fields: dict[str, list[str]] = field(default_factory=dict)  # група → невирішені поля
    examples: dict[str, str] = field(default_factory=dict)  # група → найчастіший опис


class ResearchStore:
    """research.yml: `groups: {група: {subject, researchable, fields, members, values}}`.

    `members` — хеш опису → текст; `fields` — характеристики, які модель вважає знайдними пошуком
    за `subject`; `values` — {характеристика: {value, confidence, basis, origin, sources}}.
    `value` — канонічне значення («100 мм», «SW»); порожній рядок — «знайти не вдалося».
    `origin` — `model` (пошук) або `analyst` (правка в аркуші Catalog): правки аналітика
    не перезаписуються повторним пошуком. `path=None` — лише в пам'яті."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.groups: dict[str, dict[str, object]] = {}
        self._rows: dict[str, str] = {}  # хеш опису → група
        self._lock = threading.RLock()

    def load(self) -> ResearchStore:
        raw = _read_yaml(self.path) if self.path else None
        if raw is None:
            self.groups, self._rows = {}, {}
            return self
        groups = raw.get("groups") if isinstance(raw, dict) else None
        if not isinstance(groups, dict) or not all(isinstance(v, dict) for v in groups.values()):
            raise PatternError(
                f"{self.path}: очікується `groups: {{група: …}}` (файл старого формату — "
                "запустіть parse з --fresh)"
            )
        self.groups = {str(gid): dict(entry) for gid, entry in groups.items()}
        self._rows = {
            str(key): gid for gid, entry in self.groups.items() for key in (entry.get("members") or {})
        }
        return self

    # -- групи
    def group_of(self, key: str) -> str | None:
        return self._rows.get(key)

    def group(self, gid: str) -> dict[str, object]:
        return self.groups[gid]

    def subjects(self) -> list[str]:
        return [str(entry.get("subject", "")) for entry in self.groups.values()]

    @_locked
    def add_member(
        self, subject: str, key: str, text: str, *, researchable: bool, fields: Sequence[str]
    ) -> str:
        gid = group_id(subject)
        entry = self.groups.setdefault(
            gid, {"subject": subject, "researchable": researchable, "fields": [], "members": {}, "values": {}}
        )
        entry["researchable"] = bool(entry.get("researchable")) or researchable
        known = list(entry.get("fields") or [])
        entry["fields"] = known + [name for name in fields if name not in known]
        members = entry.setdefault("members", {})
        members[key] = text  # type: ignore[index]
        self._rows[key] = gid
        return gid

    # -- значення
    def entry(self, gid: str, field_name: str) -> dict[str, object] | None:
        values = self.groups.get(gid, {}).get("values") or {}
        found = values.get(field_name) if isinstance(values, dict) else None
        return found if isinstance(found, dict) else None

    def value(self, gid: str, field_name: str) -> str | None:
        """None — рішення ще немає; EMPTY_VALUE — пошук нічого не дав."""
        found = self.entry(gid, field_name)
        return None if found is None else str(found.get("value", EMPTY_VALUE))

    def overrides(self, field_name: str, texts: Iterable[str]) -> pl.Series:
        """Значення групи для кожного унікального опису (None — немає групи чи значення)."""
        values: list[str | None] = []
        for text in texts:
            gid = self.group_of(row_key(text))
            value = self.value(gid, field_name) if gid else None
            values.append(value if value not in (None, EMPTY_VALUE) else None)
        return pl.Series("fallback", values, dtype=pl.String)

    def groups_of(self, texts: Iterable[str]) -> pl.Series:
        return pl.Series("group", [self.group_of(row_key(text)) for text in texts], dtype=pl.String)

    @_locked
    def set(
        self,
        gid: str,
        field_name: str,
        value: str,
        *,
        basis: str,
        origin: str,
        sources: Sequence[ResearchSource] = (),
        confidence: str = "",
    ) -> None:
        values = self.groups[gid].setdefault("values", {})
        values[field_name] = {  # type: ignore[index]
            "value": value,
            "confidence": confidence,
            "basis": basis,
            "origin": origin,
            "sources": [{"title": s.title, "url": s.url} for s in sources],
        }

    @_locked
    def clear(self) -> None:
        self.groups, self._rows = {}, {}
        self.save()

    @_locked
    def clear_field(self, field_name: str) -> None:
        for entry in self.groups.values():
            values = entry.get("values") or {}
            if isinstance(values, dict):
                values.pop(field_name, None)
            entry["fields"] = [name for name in entry.get("fields") or [] if name != field_name]
        self.save()

    @_locked
    def save(self) -> None:
        if self.path is not None:
            _atomic_write(self.path, {"groups": self.groups})

    def __len__(self) -> int:
        return sum(len(entry.get("values") or {}) for entry in self.groups.values())


# ── Відкриті клітинки ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class OpenRow:
    index: int  # позиція в catalog.texts
    key: str  # хеш опису
    text: str
    count: int  # скільки рядків файлу має цей опис
    missing: tuple[str, ...]  # характеристики без значення
    decided: dict[str, str]  # уже вирішені характеристики


def _unresolved(ledger: Ledger, index: int) -> bool:
    """Ні правила, ні модель парсингу не дали значення: null або «значення немає»."""
    return not bool(ledger.settled[index]) or ledger.values[index] == EMPTY_VALUE


def open_rows(
    catalog: Catalog, finals: dict[str, Ledger], specs: Sequence[FieldSpec]
) -> tuple[list[OpenRow], int]:
    """Описи з невирішеними характеристиками, найчастіші першими, і скільки пропущено.

    Опис, у якому parse не вирішив жодної характеристики, пропускається: у ньому немає жодної ознаки,
    від якої відштовхнувся б пошук (структурна перевірка — рушій лише рахує вирішені поля)."""
    found: list[OpenRow] = []
    skipped = 0
    for index, text in enumerate(catalog.texts.to_list()):
        missing = tuple(spec.name for spec in specs if _unresolved(finals[spec.name], index))
        if not missing:
            continue
        decided = {
            spec.name: str(finals[spec.name].values[index]) for spec in specs if spec.name not in missing
        }
        if not decided:
            skipped += 1
            continue
        found.append(OpenRow(index, row_key(text), text, int(catalog.counts[index]), missing, decided))
    found.sort(key=lambda row: -row.count)
    return found, skipped


# ── Групування ───────────────────────────────────────────────────────────────


def _group_rows(
    llm: LLMClient,
    config: MarketConfig,
    specs: Sequence[FieldSpec],
    store: ResearchStore,
    rows: Sequence[OpenRow],
) -> int:
    """Нові (ще без групи) описи → групи моделі, пачками. Повертає, скільки лишилось без групи."""
    system = group_system(config)
    by_name = {spec.name: spec for spec in specs}
    ungrouped = 0
    for start in range(0, len(rows), GROUP_BATCH):
        batch = list(rows[start : start + GROUP_BATCH])
        left = _assign(llm, system, by_name, store, batch)
        if left:  # модель пропустила описи: ще раз лише їх
            left = _assign(llm, system, by_name, store, left)
        ungrouped += len(left)
        store.save()
    return ungrouped


def _assign(
    llm: LLMClient,
    system: str,
    by_name: dict[str, FieldSpec],
    store: ResearchStore,
    batch: Sequence[OpenRow],
) -> list[OpenRow]:
    """Один виклик групування; повертає описи, яких модель не віднесла до жодної групи."""
    fields = [by_name[name] for name in dict.fromkeys(n for row in batch for n in row.missing)]
    listed = [
        (number, clip(row.text, ROW_CHARS, mode=ClipMode.HEAD), row.decided, row.missing)
        for number, row in enumerate(batch, start=1)
    ]
    existing = store.subjects()[:EXISTING_SUBJECTS]
    feedback = ""
    for _attempt in range(_FORMAT_ATTEMPTS):
        raw = llm.generate(
            system=system,
            prompt=group_prompt(listed, fields, existing, feedback),
            schema=GroupAnswer,
            # Відповідь росте з пачкою (id кожного опису, назви груп): типовий ліміт обірвав би JSON.
            max_output_tokens=_GROUP_TOKENS_PER_ROW * len(batch) + _GROUP_TOKENS_BASE,
        )
        try:
            answer = parse_answer(GroupAnswer, raw)
        except ResponseError as exc:
            feedback = str(exc)
            continue
        placed: set[int] = set()
        for group in answer.groups:
            subject = " ".join(group.subject.split())
            members = [n for n in dict.fromkeys(group.rows) if 1 <= n <= len(batch) and n not in placed]
            if not subject or not members:
                continue
            missing = {name for n in members for name in batch[n - 1].missing}
            chosen = {name.casefold(): name for name in missing}
            wanted = [chosen[f.casefold()] for f in group.fields if f.casefold() in chosen]
            for n in members:
                row = batch[n - 1]
                store.add_member(
                    subject,
                    row.key,
                    clip(row.text, ROW_CHARS, mode=ClipMode.HEAD),
                    researchable=group.researchable,
                    fields=wanted,
                )
            placed.update(members)
        return [row for n, row in enumerate(batch, start=1) if n not in placed]
    return list(batch)  # зірвана відповідь — описи лишаються без групи до наступного запуску


# ── Пошук ────────────────────────────────────────────────────────────────────


def run_research(
    llm: LLMClient,
    config: MarketConfig,
    catalog: Catalog,
    finals: dict[str, Ledger],
    specs: Sequence[FieldSpec],
    store: ResearchStore,
    max_search: int,
    *,
    allow_llm: bool = True,
) -> ResearchReport:
    """Невирішені описи → групи → пошук по групах, доки не вичерпано `max_search` запитів Google.

    `allow_llm=False` (`--max-calls 0`): лише вже відомі групи й значення, без жодного виклику.
    Ліміт перевіряється перед кожною хвилею з RESEARCH_WORKERS груп, тож може бути перевищений на
    запити однієї хвилі. Транспортні помилки (LLMError) зупиняють команду; кожна вже отримана
    відповідь на той момент збережена в research.yml."""
    report = ResearchReport()
    specs = [spec for spec in specs if not spec.is_derived]
    rows, report.skipped = open_rows(catalog, finals, specs)
    if allow_llm:
        fresh = [row for row in rows if store.group_of(row.key) is None]
        report.ungrouped = _group_rows(llm, config, specs, store, fresh) if fresh else 0

    members: dict[str, list[OpenRow]] = {}
    for row in rows:
        gid = store.group_of(row.key)
        if gid is not None:
            members.setdefault(gid, []).append(row)
    for gid, group_rows in members.items():
        report.group_rows[gid] = sum(row.count for row in group_rows)
        missing = {name for row in group_rows for name in row.missing}
        report.open_fields[gid] = [spec.name for spec in specs if spec.name in missing]
        report.examples[gid] = clip(group_rows[0].text, ROW_CHARS, mode=ClipMode.HEAD)
    report.groups = len(members)
    report.unsearchable = sum(1 for gid in members if not store.group(gid).get("researchable"))

    by_name = {spec.name: spec for spec in specs}
    queue: list[tuple[str, list[FieldSpec]]] = []
    for gid in sorted(members, key=lambda g: -report.group_rows[g]):
        group = store.group(gid)
        if not group.get("researchable"):
            continue
        wanted = [
            by_name[name]
            for name in report.open_fields[gid]
            if name in (group.get("fields") or []) and store.value(gid, name) is None
        ]
        if wanted:
            queue.append((gid, wanted))
    if not allow_llm or max_search <= 0 or not queue:
        report.budget_hit = bool(queue) and allow_llm
        return report

    decided_rows = {gid: rows_ for gid, rows_ in members.items()}
    system = research_system(config)
    structure = research_format_system()

    def investigate(job: tuple[str, list[FieldSpec]]) -> tuple[ResearchAnswer | None, ResearchFindings]:
        gid, wanted = job
        subject = str(store.group(gid).get("subject", ""))
        examples = [
            (clip(row.text, ROW_CHARS, mode=ClipMode.HEAD), row.decided)
            for row in decided_rows[gid][:MEMBER_EXAMPLES]
        ]
        findings = llm.research(system=system, prompt=research_prompt(subject, examples, wanted))
        context = "\n".join([subject, *(f"- {text}" for text, _decided in examples)])
        return _structure(llm, structure, findings, wanted, context), findings

    pool = ThreadPoolExecutor(max_workers=RESEARCH_WORKERS)
    try:
        for start in range(0, len(queue), RESEARCH_WORKERS):
            if llm.usage.searches >= max_search:
                report.budget_hit = True
                break
            wave = queue[start : start + RESEARCH_WORKERS]
            # Запис — тут, по порядку: research.yml і Catalog не залежать від того, хто відповів першим.
            for (gid, wanted), (answer, findings) in zip(wave, pool.map(investigate, wave), strict=True):
                if answer is None:
                    report.failed += 1
                    continue
                report.searched += 1
                _store_answer(store, gid, wanted, answer, findings)
                store.save()  # пошук платний: перерваний запуск не втрачає вже знайдене
                for spec in wanted:
                    value = store.value(gid, spec.name) or EMPTY_VALUE
                    report.found += value != EMPTY_VALUE
                    report.empty += value == EMPTY_VALUE
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return report


def _structure(
    llm: LLMClient, system: str, findings: ResearchFindings, fields: Sequence[FieldSpec], text: str
) -> ResearchAnswer | None:
    """Нотатка пошуку → JSON. Значення, що не проходить структуру (не одне число, поза переліком),
    перепитується один раз із причиною: вибір (напр. з діапазону) робить модель, не рушій.
    Відповідь, яку й після цього не прийнято, зберігається — _store_answer запише причину."""
    feedback = ""
    answer: ResearchAnswer | None = None
    for _attempt in range(_FORMAT_ATTEMPTS):
        prompt = research_format_prompt(findings.text, fields, text, feedback)
        raw = llm.generate(system=system, prompt=prompt, schema=ResearchAnswer)
        try:
            answer = parse_answer(ResearchAnswer, raw)
        except ResponseError as exc:
            feedback = str(exc)
            continue
        problems = _rejected_items(answer, fields)
        if not problems:
            return answer
        feedback = "\n".join(problems)
    return answer


def _rejected_items(answer: ResearchAnswer, fields: Sequence[FieldSpec]) -> list[str]:
    """Пояснення для моделі: які значення не пройшли структурну перевірку і чому."""
    by_name = {item.field.casefold(): item for item in answer.items}
    problems: list[str] = []
    for spec in fields:
        item = by_name.get(spec.name.casefold())
        if item is None or item.value is None:
            continue
        try:
            checked_value(item.value, spec)
        except ResponseError as exc:
            problems.append(f"- {spec.name}: «{item.value}» — {exc}")
    return problems


def _store_answer(
    store: ResearchStore,
    gid: str,
    fields: Sequence[FieldSpec],
    answer: ResearchAnswer,
    findings: ResearchFindings,
) -> None:
    sources = findings.sources
    by_name = {item.field.casefold(): item for item in answer.items}
    for spec in fields:
        item = by_name.get(spec.name.casefold())
        if item is None:
            store.set(gid, spec.name, EMPTY_VALUE, basis=_NO_ANSWER, origin="model")
            continue
        try:
            value = checked_value(item.value, spec)
        except ResponseError as exc:
            # Структура не пройшла: значення не беремо, але аналітик бачить, що запропонувала модель.
            basis = f"{exc.reason}: «{item.value}». {item.basis}".strip()
            store.set(gid, spec.name, EMPTY_VALUE, basis=basis, origin="model", sources=sources)
            continue
        store.set(
            gid,
            spec.name,
            value,
            basis=item.basis or "",
            origin="model",
            sources=sources,
            confidence=(item.confidence or "") if value != EMPTY_VALUE else "",
        )


# ── Аркуш Catalog ────────────────────────────────────────────────────────────


def cell_of(value: str, spec: FieldSpec) -> object:
    """Значення для клітинки Catalog: для виміру — число (одиниця — в колонці «одиниця»)."""
    if spec.is_measure and value != EMPTY_VALUE:
        number = measure_number(value)
        return number if number is not None else value
    return value


def value_of_cell(cell: object, spec: FieldSpec) -> str:
    """Клітинка Catalog → канонічне значення. Порожнє — «не знайдено»."""
    if cell is None or (isinstance(cell, str) and not cell.strip()):
        return EMPTY_VALUE
    if not spec.is_measure:
        text = _fmt(cell) if isinstance(cell, float) else str(cell).strip()  # «1001» читається як 1001.0
        return normalize_value(text, spec) if spec.is_closed else text
    number = cell if isinstance(cell, (int, float)) else _as_number(str(cell))
    if number is None:
        return measure_format(str(cell).strip(), spec)  # текст із одиницею, напр. «100 мм»
    unit = measure_unit(spec)
    return measure_format(f"{_fmt(number)} {unit}".strip(), spec)


def _as_number(text: str) -> float | None:
    try:
        return float(text.strip().replace(",", "."))
    except ValueError:
        return None


def _fmt(number: float) -> str:
    return str(int(number)) if float(number).is_integer() else str(number)


def _shown(value: str, spec: FieldSpec) -> str:
    """Як записане значення читається назад із клітинки Catalog (число виміру — без одиниці)."""
    try:
        return value_of_cell(cell_of(value, spec), spec)
    except (ResponseError, PatternError):
        return value


def apply_catalog_edits(
    store: ResearchStore,
    rows: Sequence[dict[str, object]],
    specs: Sequence[FieldSpec],
    rejected: list[str] | None = None,
) -> int:
    """Правки аналітика в аркуші Catalog → research.yml (origin = analyst). Повертає кількість змін.

    Правка стосується групи — тобто всіх її описів. Аналітик може й вписати значення, якого пошук
    не дав. Правка, що не проходить структуру (немає в закритому переліку тощо), не береться; її
    `lookup` дописується в `rejected`, щоб аналітик дізнався, що наступний запис Catalog її не збереже."""
    by_name = {spec.name: spec for spec in specs}
    changed = 0
    for row in rows:
        lookup = str(row.get(LOOKUP_COLUMN) or "")
        gid, _sep, field_name = lookup.partition("|")  # ключ групи — хеш без «|»; назва поля може його мати
        spec = by_name.get(field_name)
        if spec is None or gid not in store.groups:
            continue
        if WRITTEN_COLUMN in row and _same_cell(row.get(VALUE_COLUMN), row.get(WRITTEN_COLUMN)):
            continue  # аналітик не змінював значення, яке ADN записав у цей Catalog
        try:
            value = value_of_cell(row.get(VALUE_COLUMN), spec)
        except (ResponseError, PatternError):
            if rejected is not None:
                rejected.append(lookup)
            continue
        current = store.entry(gid, field_name) or {}
        stored = str(current.get("value", EMPTY_VALUE))
        # Порівняння з тим, як записане значення читається з клітинки: інакше «100 мм» без однозначної
        # одиниці в hint читається як «100» і кожен запуск вважав би це правкою аналітика.
        if value != stored and value != _shown(stored, spec):
            store.set(
                gid,
                field_name,
                value,
                basis=str(current.get("basis", "")),
                origin="analyst",
                confidence=str(current.get("confidence", "")),
                sources=[
                    ResearchSource(s.get("title", ""), s.get("url", "")) for s in current.get("sources") or []
                ],
            )
            changed += 1
    if changed:
        store.save()
    return changed


def _same_cell(value: object, written: object) -> bool:
    """Клітинки однакові з точністю до того, як Excel/читач повертає їх (число ↔ текст, порожнє)."""

    def plain(cell: object) -> str:
        if cell is None:
            return ""
        if isinstance(cell, float) and cell.is_integer():
            return str(int(cell))
        return str(cell).strip()

    return plain(value) == plain(written)


def catalog_sheet(
    store: ResearchStore, specs: Sequence[FieldSpec], report: ResearchReport | None
) -> CatalogSheet:
    """Аркуш Catalog: рядок на групу × невирішену характеристику — за порядком полів, потім за розміром.

    Порожнє значення теж має рядок: аналітик бачить, чому його немає, і може вписати власне."""
    by_name = {spec.name: spec for spec in specs if not spec.is_derived}
    order = {name: position for position, name in enumerate(by_name)}
    rows: list[list[object]] = []
    keys: list[tuple[int, int, str]] = []
    if report is not None:
        for gid, open_fields in report.open_fields.items():
            group = store.group(gid)
            for name in open_fields:
                spec = by_name.get(name)
                if spec is None:
                    continue
                entry = store.entry(gid, name)
                value = str(entry.get("value", EMPTY_VALUE)) if entry else EMPTY_VALUE
                basis = str(entry.get("basis", "")) if entry else _why_empty(group, name)
                sources = (entry.get("sources") or []) if entry else []
                cell = cell_of(value, spec)
                rows.append(
                    [
                        str(group.get("subject", "")),
                        name,
                        cell,
                        measure_unit(spec) if spec.is_measure else "",
                        str(entry.get("confidence", "")) if entry else "",
                        report.group_rows.get(gid, 0),
                        report.examples.get(gid, ""),
                        basis,
                        "; ".join(str(s.get("title", "")) for s in sources if isinstance(s, dict)),
                        "\n".join(str(s.get("url", "")) for s in sources if isinstance(s, dict)),
                        f"{gid}|{name}",
                        cell,
                        str(entry.get("origin", "model")) if entry else "",
                    ]
                )
                keys.append((order[name], -report.group_rows.get(gid, 0), str(group.get("subject", ""))))
    ordered = [row for _key, row in sorted(zip(keys, rows, strict=True), key=lambda pair: pair[0])]
    choices = {spec.name: spec.values for spec in by_name.values() if spec.is_closed}
    return CatalogSheet(
        header=CATALOG_HEADER,
        rows=ordered,
        hidden=_HIDDEN,
        editable=VALUE_COLUMN,
        lookup=LOOKUP_COLUMN,
        field_column=FIELD_COLUMN,
        choices=choices,
        widths=_WIDTHS,
        wrap=_WRAP,
    )


def _why_empty(group: dict[str, object], field_name: str) -> str:
    if not group.get("researchable"):
        return _NOT_SEARCHABLE
    if field_name not in (group.get("fields") or []):
        return _NOT_FOR_SUBJECT
    return _NOT_YET
