"""research: припущення для характеристик, які правила й модель парсингу не визначили.

Після parse невирішені описи групуються моделлю за спільними ознаками (той самий товар чи лінійка
виробника) — один пошук у вебі (Google Search grounding) на групу, а не на опис. Опис, у якому
parse не знайшов жодної характеристики, у групування не йде: шукати немає за чим. Модель також
вирішує, які з відсутніх характеристик пошук за групою може встановити, — інші не шукаються.

Результат — `research.yml` (групи, їхні описи й значення з обґрунтуванням і джерелами). Аркуш
Catalog показує рядок на групу × характеристику; у робочому аркуші значення research жовті.
Рушій не знає ринку: що шукати, які значення дозволені, як групувати — вирішує модель за конфігом."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import polars as pl

from adn.config import FieldSpec, MarketConfig
from adn.engine import Catalog, ClipMode, Ledger, clip
from adn.llm import LLMClient, ResearchFindings, ResearchSource
from adn.parsing import (
    checked_value,
    measure_checked,
    measure_column,
    measure_number,
    measure_unit,
    normalize_value,
)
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
from adn.tables import CatalogCell, CatalogSheet, CellState

RESEARCH_FILE = "research.yml"
CATALOG_SHEET = "Catalog"

# Аркуш Catalog — довідник: рядок на групу, колонка на характеристику (див. catalog_sheet).
SUBJECT_COLUMN = "товар"
ROWS_COLUMN = "рядків"
CONFIDENCE_COLUMN = "впевненість"
SOURCE_COLUMN = "джерело"
EXAMPLE_COLUMN = "приклад опису"
GROUP_COLUMN = "adn_group"  # ключ групи: той самий у прихованій колонці аркуша даних
OPEN_COLUMN = "adn_open"  # характеристики групи, які аналітик може правити (через «|»)
WRITTEN_PREFIX = (
    "adn:"  # «adn:<колонка>» — що ADN записав у клітинку; правка — значення, що від нього відрізняється.
)
# Так Catalog, старіший за research.yml (збій, --fresh), не читається як правки.
_CONFIDENCE = {"low": 0, "medium": 1, "high": 2}
EXAMPLE_CHARS = 120
DECIDED_SHOWN = 3  # скільки різних значень з тексту показати в сірій клітинці

# Скільки символів опису показати моделі й аналітикові: початок і кінець (ClipMode.ENDS) — митне
# формулювання на початку, марка й виробник — у хвості.
ROW_CHARS = 300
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
_UNSETTLED = (
    "parse не розібрав це значення в тексті (відповідь моделі не пройшла перевірку) — наступний parse "
    "спитає знову; можна вписати значення"
)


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
    queued: int = 0  # груп, які пошук може доповнити (досліджувані, з відкритими полями без значення)
    group_rows: dict[str, int] = field(default_factory=dict)  # група → рядків файлу
    open_fields: dict[str, list[str]] = field(default_factory=dict)  # група → невирішені поля
    examples: dict[str, str] = field(default_factory=dict)  # група → найчастіший опис
    decided: dict[str, dict[str, list[str]]] = field(default_factory=dict)  # група → поле → значення з тексту
    unsettled: dict[str, set[str]] = field(
        default_factory=dict
    )  # група → поля, які parse не вирішив у всіх її рядках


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

    def overrides(
        self, field_name: str, texts: Iterable[str], skip: Collection[str] = ()
    ) -> pl.Series:
        """Значення групи для кожного унікального опису (None — немає групи чи значення).

        `skip` — хеші описів, де значення не підставляється (пропозиція чекає review)."""
        values: list[str | None] = []
        for text in texts:
            key = row_key(text)
            gid = None if key in skip else self.group_of(key)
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
    def drop_invalid(self, specs: Sequence[FieldSpec]) -> dict[str, list[str]]:
        """Конфіг змінився: значення, що не проходять перевірку за ним (значення переліку прибрано,
        інша одиниця виміру), більше не застосовуються — інакше вони потрапили б у таблицю.
        Їхні групи знову відкриті для пошуку й правок. Повертає характеристика → прибрані значення."""
        by_name = {spec.name: spec for spec in specs}
        dropped: dict[str, list[str]] = {}
        for entry in self.groups.values():
            values = entry.get("values")
            if not isinstance(values, dict):
                continue
            for name in list(values):
                spec = by_name.get(name)
                found = values[name]
                value = str(found.get("value", EMPTY_VALUE)) if isinstance(found, dict) else ""
                if spec is None or value == EMPTY_VALUE:
                    continue
                try:
                    valid = checked_value(value, spec) == value
                except ResponseError:
                    valid = False
                if not valid:
                    del values[name]
                    if value not in dropped.setdefault(name, []):
                        dropped[name].append(value)
        if dropped:
            self.save()
        return dropped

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
    unsettled: tuple[str, ...] = ()  # з них parse не вирішив (не «значення немає»): спитає знову


def _unresolved(ledger: Ledger, index: int) -> bool:
    """Ні правила, ні модель парсингу не дали значення: null або «значення немає»."""
    return not bool(ledger.settled[index]) or ledger.values[index] == EMPTY_VALUE


def open_rows(
    catalog: Catalog,
    finals: dict[str, Ledger],
    specs: Sequence[FieldSpec],
    held: Mapping[str, Collection[str]] | None = None,
) -> tuple[list[OpenRow], int]:
    """Описи з невирішеними характеристиками, найчастіші першими, і скільки пропущено.

    Опис, у якому parse не вирішив жодної характеристики, пропускається: у ньому немає жодної ознаки,
    від якої відштовхнувся б пошук (структурна перевірка — рушій лише рахує вирішені поля).
    `held` — характеристика → хеші описів, де вона чекає review: там вона не «відсутня»."""
    held = held or {}
    found: list[OpenRow] = []
    skipped = 0
    for index, text in enumerate(catalog.texts.to_list()):
        key = row_key(text)
        missing = tuple(
            spec.name
            for spec in specs
            if _unresolved(finals[spec.name], index) and key not in held.get(spec.name, ())
        )
        if not missing:
            continue
        decided = {
            spec.name: str(finals[spec.name].values[index]) for spec in specs if spec.name not in missing
        }
        if not decided:
            skipped += 1
            continue
        unsettled = tuple(name for name in missing if not bool(finals[name].settled[index]))
        found.append(OpenRow(index, key, text, int(catalog.counts[index]), missing, decided, unsettled))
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
        (number, clip(row.text, ROW_CHARS, mode=ClipMode.ENDS), row.decided, row.missing)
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
                    clip(row.text, ROW_CHARS, mode=ClipMode.ENDS),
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
    held: Mapping[str, Collection[str]] | None = None,
) -> ResearchReport:
    """Невирішені описи → групи → пошук по групах, доки не вичерпано `max_search` запитів Google.

    `allow_llm=False` (`--max-calls 0`): лише вже відомі групи й значення, без жодного виклику.
    Ліміт перевіряється перед кожною хвилею з RESEARCH_WORKERS груп, тож може бути перевищений на
    запити однієї хвилі. Транспортні помилки (LLMError) зупиняють команду; кожна вже отримана
    відповідь на той момент збережена в research.yml."""
    report = ResearchReport()
    specs = [spec for spec in specs if not spec.is_derived]
    rows, report.skipped = open_rows(catalog, finals, specs, held)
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
        report.examples[gid] = clip(group_rows[0].text, ROW_CHARS, mode=ClipMode.ENDS)
        known: dict[str, list[str]] = {}
        for row in group_rows:
            for name, value in row.decided.items():
                if value and value != EMPTY_VALUE and value not in known.setdefault(name, []):
                    known[name].append(value)
        report.decided[gid] = known
        report.unsettled[gid] = set.intersection(*(set(row.unsettled) for row in group_rows))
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
    report.queued = len(queue)
    if not allow_llm or max_search <= 0 or not queue:
        # «Ліміт вичерпано» — лише коли пошук був дозволений: групи без пошуку — свідомий вибір.
        report.budget_hit = bool(queue) and allow_llm and max_search > 0
        return report

    decided_rows = {gid: rows_ for gid, rows_ in members.items()}
    system = research_system(config)
    structure = research_format_system()

    def investigate(job: tuple[str, list[FieldSpec]]) -> tuple[ResearchAnswer | None, ResearchFindings]:
        gid, wanted = job
        subject = str(store.group(gid).get("subject", ""))
        examples = [
            (clip(row.text, ROW_CHARS, mode=ClipMode.ENDS), row.decided)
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
    if number is None:  # текст із одиницею, напр. «100 мм»: та сама перевірка, що й відповідь моделі
        return measure_checked(str(cell).strip(), spec)
    unit = measure_unit(spec)
    return measure_checked(f"{_fmt(number)} {unit}".strip(), spec)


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


def catalog_column(spec: FieldSpec) -> str:
    """Колонка характеристики в Catalog — як на аркуші даних («товщина (мм)» для виміру)."""
    return measure_column(spec) if spec.is_measure else spec.name


def apply_catalog_edits(
    store: ResearchStore,
    rows: Sequence[dict[str, object]],
    specs: Sequence[FieldSpec],
    rejected: list[str] | None = None,
) -> int:
    """Правки аналітика в аркуші Catalog → research.yml (origin = analyst). Повертає кількість змін.

    Правка стосується групи — тобто всіх її описів. Читаються лише клітинки, які аналітик міг
    правити (`adn_open`); значення, визначені з тексту, — ні. Аналітик може й вписати значення,
    якого пошук не дав. Правка, що не проходить структуру (немає в закритому переліку тощо), не
    береться; «група|характеристика» дописується в `rejected`, щоб аналітик дізнався, що наступний
    запис Catalog її не збереже."""
    by_name = {spec.name: spec for spec in specs if not spec.is_derived}
    changed = 0
    for row in rows:
        gid = str(row.get(GROUP_COLUMN) or "")
        if gid not in store.groups:
            continue
        for field_name in str(row.get(OPEN_COLUMN) or "").split("|"):
            spec = by_name.get(field_name)
            if spec is None:
                continue
            column = catalog_column(spec)
            written = f"{WRITTEN_PREFIX}{column}"
            if column not in row or written not in row or _same_cell(row.get(column), row.get(written)):
                continue  # аналітик не змінював значення, яке ADN записав у цей Catalog
            try:
                value = value_of_cell(row.get(column), spec)
            except (ResponseError, PatternError):
                if rejected is not None:
                    rejected.append(f"{gid}|{field_name}")
                continue
            current = store.entry(gid, field_name) or {}
            stored = str(current.get("value", EMPTY_VALUE))
            # Порівняння з тим, як записане значення читається з клітинки: інакше «100 мм» без однозначної
            # одиниці в hint читається як «100» і кожен запуск вважав би це правкою аналітика.
            if value == stored or value == _shown(stored, spec):
                continue
            # Упевненість і джерела стосувались значення пошуку, не правки: їх не переносимо, а в
            # поясненні лишаємо, що давав пошук (повторна правка це пояснення зберігає).
            store.set(gid, field_name, value, basis=_edit_basis(current), origin="analyst")
            changed += 1
    if changed:
        store.save()
    return changed


def _edit_basis(current: dict[str, object]) -> str:
    """Пояснення до правки аналітика: що давав пошук (якщо давав)."""
    basis = str(current.get("basis") or "")
    if not current or current.get("origin") == "analyst":
        return basis
    found = str(current.get("value") or "")
    if found in ("", EMPTY_VALUE):
        return f"пошук не знайшов: {basis}" if basis else ""
    confidence = str(current.get("confidence") or "")
    head = f"пошук давав «{found}»" + (f" ({confidence})" if confidence else "")
    return f"{head}: {basis}" if basis else head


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
    """Аркуш Catalog — довідник: рядок на групу товарів, колонка на характеристику (порядок конфігу).

    Клітинка відкритої характеристики (rules її не дали) — значення Researcher (жовта), правка
    аналітика (зелена) або порожня з поясненням у коментарі; її можна правити. Характеристика, яку
    визначено з тексту рядків групи, — сіра, лише для перегляду. Похідних полів (`from`) тут немає:
    їх обчислює parse з джерела. Рядки — найбільші групи першими."""
    base = [spec for spec in specs if not spec.is_derived]
    columns = {spec.name: catalog_column(spec) for spec in base}
    header = [
        SUBJECT_COLUMN,
        ROWS_COLUMN,
        *columns.values(),
        CONFIDENCE_COLUMN,
        SOURCE_COLUMN,
        EXAMPLE_COLUMN,
        GROUP_COLUMN,
        OPEN_COLUMN,
        *(f"{WRITTEN_PREFIX}{column}" for column in columns.values()),
    ]
    lines: list[tuple[tuple[int, str], list[CatalogCell]]] = []
    for gid, open_fields in (report.open_fields if report is not None else {}).items():
        group = store.group(gid)
        subject = str(group.get("subject", ""))
        decided = report.decided.get(gid, {}) if report is not None else {}
        cells: list[CatalogCell] = []
        written: list[object] = []
        editable: list[str] = []
        confidences: list[str] = []
        sources: dict[str, str] = {}
        for spec in base:
            if spec.name not in open_fields:
                cells.append(CatalogCell(_decided_cell(decided.get(spec.name, []), spec), CellState.DECIDED))
                written.append(None)
                continue
            editable.append(spec.name)
            entry = store.entry(gid, spec.name)
            value = str(entry.get("value", EMPTY_VALUE)) if entry else EMPTY_VALUE
            unsettled = report is not None and spec.name in report.unsettled.get(gid, set())
            if entry is None:
                cell = CatalogCell(
                    None, CellState.OPEN, _UNSETTLED if unsettled else _why_empty(group, spec.name)
                )
            elif value == EMPTY_VALUE:
                cell = CatalogCell(None, CellState.OPEN, str(entry.get("basis", "")))
            else:
                confidence = str(entry.get("confidence", ""))
                analyst = entry.get("origin") == "analyst"
                if confidence and not analyst:
                    confidences.append(confidence)
                note = " · ".join(
                    p for p in ("аналітик" if analyst else confidence, str(entry.get("basis", ""))) if p
                )
                cell = CatalogCell(
                    cell_of(value, spec), CellState.ANALYST if analyst else CellState.RESEARCH, note
                )
            for source in (entry.get("sources") or []) if entry else []:
                if isinstance(source, dict) and source.get("url"):
                    sources.setdefault(str(source["url"]), str(source.get("title") or ""))
            others = decided.get(spec.name)
            if others:  # частина рядків групи має значення з тексту — аналітик бачить яке
                shown = "; ".join(others[:DECIDED_SHOWN])
                cell = CatalogCell(
                    cell.value, cell.state, f"{cell.note}\nз тексту в інших рядках: {shown}".strip()
                )
            cells.append(cell)
            written.append(cell.value)
        rows = report.group_rows.get(gid, 0) if report is not None else 0
        full = report.examples.get(gid, "") if report is not None else ""
        line = [
            CatalogCell(subject),
            CatalogCell(rows),
            *cells,
            CatalogCell(min(confidences, key=lambda c: _CONFIDENCE.get(c, 0)) if confidences else None),
            _source_cell(sources),
            CatalogCell(clip(full, EXAMPLE_CHARS, mode=ClipMode.ENDS), CellState.PLAIN, full),
            CatalogCell(gid),
            CatalogCell("|".join(editable)),
            *(CatalogCell(value) for value in written),
        ]
        lines.append(((-rows, subject), line))
    widths: dict[str, float] = {
        SUBJECT_COLUMN: 30,
        ROWS_COLUMN: 7,
        CONFIDENCE_COLUMN: 11,
        SOURCE_COLUMN: 24,
        EXAMPLE_COLUMN: 50,
    }
    for column in columns.values():
        widths[column] = min(max(len(column) + 2, 12), 18)
    return CatalogSheet(
        header=header,
        rows=[line for _key, line in sorted(lines, key=lambda pair: pair[0])],
        key=GROUP_COLUMN,
        fields=columns,
        hidden=[
            name for name in header if name in (GROUP_COLUMN, OPEN_COLUMN) or name.startswith(WRITTEN_PREFIX)
        ],
        choices={columns[spec.name]: spec.values for spec in base if spec.is_closed},
        numbers=[columns[spec.name] for spec in base if spec.is_measure],
        widths=widths,
    )


def _decided_cell(values: Sequence[str], spec: FieldSpec) -> object:
    """Значення з тексту для сірої клітинки: одне — як у колонці даних (число виміру), кілька — через «; »."""
    if len(values) == 1:
        return cell_of(values[0], spec)
    if not values:
        return None
    shown = "; ".join(
        _fmt(c) if isinstance(c, float) else str(c)
        for c in (cell_of(v, spec) for v in values[:DECIDED_SHOWN])
    )
    return shown + ("; …" if len(values) > DECIDED_SHOWN else "")


def _source_cell(sources: dict[str, str]) -> CatalogCell:
    """Перше джерело групи — посиланням (назва сайту), решта — у коментарі."""
    if not sources:
        return CatalogCell(None)
    url, title = next(iter(sources.items()))
    label = (title or urlparse(url).netloc.removeprefix("www.")) + (
        f" +{len(sources) - 1}" if len(sources) > 1 else ""
    )
    note = "\n".join(f"{t or urlparse(u).netloc} — {u}" for u, t in sources.items())
    return CatalogCell(label, CellState.PLAIN, note, link=url)


def _why_empty(group: dict[str, object], field_name: str) -> str:
    if not group.get("researchable"):
        return _NOT_SEARCHABLE
    if field_name not in (group.get("fields") or []):
        return _NOT_FOR_SUBJECT
    return _NOT_YET
