from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import polars as pl
import pytest

from adn.config import MarketConfig
from adn.llm import ResearchFindings, Usage

Responder = Callable[[str, str], dict[str, Any] | str]


def row_of(prompt: str) -> str:
    """Рядок ROW із промпту, який бачить модель ("" — промпт без ROW, як перевірка шаблону)."""
    if "ROW:\n" not in prompt:
        return ""
    return prompt.split("ROW:\n", 1)[1].split("\n\n", 1)[0]


class FakeLLM:
    """Скриптована «модель»: responder(row, prompt) → dict (JSON) або сирий текст."""

    model = "fake"

    def __init__(
        self,
        responder: Responder,
        *,
        by_system: bool = False,
        researcher: Callable[[str], ResearchFindings] | None = None,
    ) -> None:
        self.responder = responder
        self.by_system = by_system  # responder(row, prompt, system): поля parse йдуть паралельно
        self.researcher = researcher  # пошук у вебі: prompt → нотатка з джерелами
        self.usage = Usage()
        self.prompts: list[str] = []
        self.systems: list[str] = []
        self.research_prompts: list[str] = []

    def generate(
        self, *, system: str, prompt: str, schema: type, max_output_tokens: int | None = None
    ) -> str:
        self.prompts.append(prompt)
        self.systems.append(system)
        self.usage.add(input_tokens=len(system + prompt) // 3, output_tokens=20)
        args = (row_of(prompt), prompt, system) if self.by_system else (row_of(prompt), prompt)
        reply = self.responder(*args)
        return reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)

    def research(self, *, system: str, prompt: str) -> ResearchFindings:
        if self.researcher is None:
            raise AssertionError(f"research не очікувався: {prompt[:80]}")
        self.research_prompts.append(prompt)
        self.usage.add(input_tokens=len(system + prompt) // 3, output_tokens=40)
        self.usage.add_searches(1)
        return self.researcher(prompt)

    def cost(self) -> float | None:
        return self.usage.cost(0.30, 2.50)


@pytest.fixture
def config() -> MarketConfig:
    return MarketConfig.model_validate(
        {
            "name": "Тестовий ринок",
            "description": "Тестовий опис ринку.",
            "fields": {
                "бренд": "торгова марка",
                "вага": "вага товару",
                "тип": ["вологий", "сухий"],
            },
        }
    )


@pytest.fixture
def frame() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "id": [1, 2, 3, 4, 5, 6, 7, 8],
            "Номенклатура": [
                "Корм сухий Alpha для собак 400 г",
                "Корм сухий Alpha для собак 1,5 кг",
                "Корм вологий Beta для котів 85 г",
                "Корм  вологий  Beta для котів 85 г",  # дубль після нормалізації
                "Послуги доставки",
                "Доставка вантажу",
                "",
                None,
            ],
        }
    )
