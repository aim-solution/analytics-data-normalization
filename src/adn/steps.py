"""Підсумок кроку пайплайна: спільний для CLI-команд і керованого режиму."""

from __future__ import annotations

from typing import NamedTuple


class StepResult(NamedTuple):
    unfinished: int = 0  # рядків без рішення (ліміт викликів або збої)
    pending: int = 0  # пропозицій моделі, що чекають review
    unfilled: int = 0  # parse: рядків із порожньою характеристикою (є що досліджувати)
    searchable: int = 0  # parse з research: груп, які може доповнити пошук у Google
