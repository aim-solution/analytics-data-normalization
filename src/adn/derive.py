"""Похідні характеристики (`from` у конфігу): значення виводиться зі значення іншої характеристики.

Модель отримує унікальні значення джерела пачками («1180x580x50», «100x1200x7500») і для кожного
повертає значення цільової характеристики. Регулярних виразів тут немає: рішення — на кожне
значення джерела, тож положення числа в записі нічого не вирішує. Рушій перевіряє лише структуру
(перелік, одне число в одиниці конфігу) і зберігає відповідь у `derived.yml`."""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from adn.config import FieldSpec, MarketConfig
from adn.llm import LLMClient
from adn.parsing import checked_value
from adn.prompts import derive_prompt, derive_system
from adn.rules import EMPTY_VALUE, PatternError, _atomic_write, _locked, _read_yaml
from adn.schemas import DeriveAnswer, ResponseError, parse_answer

DERIVED_FILE = "derived.yml"
DERIVE_BATCH = 50  # значень джерела в одному виклику
_ATTEMPTS = 2  # відхилені значення (не за форматом, пропущені) перепитуються один раз
# Відповідь — запис на кожне значення: типовий ліміт (LLM_MAX_OUTPUT_TOKENS) обірвав би JSON пачки.
_TOKENS_PER_ITEM = 30
_TOKENS_BASE = 256


class DerivedStore:
    """derived.yml: `характеристика → {значення джерела → значення}` ("" — значення немає)."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.data: dict[str, dict[str, str]] = {}
        self._lock = threading.RLock()

    def load(self) -> DerivedStore:
        raw = _read_yaml(self.path) if self.path else None
        if raw is None:
            self.data = {}
            return self
        if not isinstance(raw, dict) or not all(isinstance(v, dict) for v in raw.values()):
            raise PatternError(f"{self.path}: очікується «характеристика → {{значення джерела → значення}}»")
        self.data = {str(k): {str(a): str(b or "") for a, b in v.items()} for k, v in raw.items()}
        return self

    def get(self, field_name: str, source: str) -> str | None:
        return self.data.get(field_name, {}).get(source)

    def mapped(self, field_name: str) -> int:
        return len(self.data.get(field_name, {}))

    @_locked
    def set(self, field_name: str, source: str, value: str) -> None:
        self.data.setdefault(field_name, {})[source] = value

    @_locked
    def clear_field(self, field_name: str) -> None:
        if self.data.pop(field_name, None) is not None:
            self.save()

    @_locked
    def save(self) -> None:
        if self.path is not None:
            _atomic_write(self.path, self.data)


@dataclass
class DeriveReport:
    calls: int = 0
    asked: int = 0  # значень джерела, які питали в моделі
    unresolved: int = 0  # значень без відповіді (ліміт викликів, збій)


def derive_values(
    llm: LLMClient,
    config: MarketConfig,
    spec: FieldSpec,
    source: FieldSpec,
    values: Sequence[str],
    store: DerivedStore,
    max_calls: int,
) -> DeriveReport:
    """Значення джерела, яких ще немає в `derived.yml`, — у модель пачками; відповіді — у сховище."""
    report = DeriveReport()
    todo = [value for value in dict.fromkeys(values) if value and store.get(spec.name, value) is None]
    system = derive_system(config, spec, source)
    for start in range(0, len(todo), DERIVE_BATCH):
        batch = todo[start : start + DERIVE_BATCH]
        report.asked += len(batch)
        pending = dict(enumerate(batch, start=1))
        feedback = ""
        for _attempt in range(_ATTEMPTS):
            if not pending or report.calls >= max_calls:
                break
            raw = llm.generate(
                system=system,
                prompt=derive_prompt(list(pending.items()), feedback),
                schema=DeriveAnswer,
                max_output_tokens=_TOKENS_PER_ITEM * len(pending) + _TOKENS_BASE,
            )
            report.calls += 1
            try:
                answer = parse_answer(DeriveAnswer, raw)
            except ResponseError as exc:
                feedback = str(exc)
                continue
            problems: list[str] = []
            answered: set[int] = set()
            for item in answer.items:
                origin = pending.get(item.id)
                if origin is None:
                    continue
                answered.add(item.id)
                try:
                    value = checked_value(item.value, spec)
                except ResponseError as exc:
                    problems.append(f"[{item.id}] «{item.value}» — {exc}")
                    continue
                store.set(spec.name, origin, value if value != EMPTY_VALUE else "")
                del pending[item.id]
            missed = [f"[{item_id}]" for item_id in pending if item_id not in answered]
            if missed:
                problems.append(f"немає відповіді для {', '.join(missed)}")
            feedback = "\n".join(problems)
        report.unresolved += len(pending)
        store.save()
    return report
