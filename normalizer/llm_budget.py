"""Стеля вхідного промпта для однієї партії adn learn.

Цифри під Gemini 2.5 Flash (Vertex, вересень 2026):
вхід $0.30 / 1M, відповідь $2.50 / 1M. У запиті thinkingBudget=256,
тому на відповідь закладаємо 500 токенів (думання + коротке JSON).

Дефолт 8 000 вхідних токенів — поточна партія з 6 коротких описів
(~2 тис.) заповнює шкалу приблизно на третину і лишається зеленою.
Стеля 40 000: навіть 20 таких викликів з запасом на відповідь
виходять близько $0.04, далеко від $0.15.
Окремо відсікаємо оцінку, якщо вона сама перетинає $0.15.
"""
from .env import get

FLASH_INPUT_USD_PER_MILLION = 0.30
FLASH_OUTPUT_USD_PER_MILLION = 2.50
OUTPUT_RESERVE_PER_CALL = 500
BUDGET_USD = 0.15
DEFAULT_INPUT_TOKENS = 8_000
MAX_INPUT_TOKENS = 40_000


def estimate_tokens(text: str) -> int:
    """Груба оцінка: латиниця ~4 символи/токен, кирилиця ~2."""
    if not text:
        return 0
    ascii_n = sum(1 for ch in text if ord(ch) < 128)
    other = len(text) - ascii_n
    return max(1, (ascii_n + 3) // 4 + (other + 1) // 2)


def heat_style(ratio: float) -> str:
    if ratio < 0.40:
        return "green"
    if ratio < 0.70:
        return "yellow"
    if ratio < 0.90:
        return "dark_orange"
    return "red"


def meter(ratio: float, width: int = 16) -> str:
    capped = min(max(ratio, 0.0), 1.0)
    filled = round(width * capped)
    return "█" * filled + "░" * (width - filled)


def resolve_input_limit(override=None, *, default=None, ceiling=None):
    """Повертає (ліміт, стеля, примітка якщо прапор урізали)."""
    if default is None:
        default = _positive(get("ADN_LLM_INPUT_TOKENS", ""), DEFAULT_INPUT_TOKENS)
    if ceiling is None:
        ceiling = _positive(get("ADN_LLM_INPUT_TOKENS_MAX", ""), MAX_INPUT_TOKENS)
    default = min(default, ceiling)
    if override is None:
        return default, ceiling, None
    chosen = _positive(override, default)
    if chosen > ceiling:
        return ceiling, ceiling, f"прапор {chosen} урізано до стелі {ceiling}"
    return chosen, ceiling, None


def assess_prompt(input_tokens: int, calls: int, limit: int):
    input_cost = input_tokens * FLASH_INPUT_USD_PER_MILLION / 1_000_000
    output_cost = calls * OUTPUT_RESERVE_PER_CALL * FLASH_OUTPUT_USD_PER_MILLION / 1_000_000
    cost = input_cost + output_cost
    token_ratio = (input_tokens / limit) if limit else 1.0
    cost_ratio = cost / BUDGET_USD if BUDGET_USD else 1.0
    blocked = False
    reason = ""
    if input_tokens > limit:
        blocked = True
        reason = f"вхід {input_tokens} токенів вищий за ліміт {limit}"
    elif cost > BUDGET_USD:
        blocked = True
        reason = f"оцінка ${cost:.3f} вища за ${BUDGET_USD:.2f}"
    return {
        "input_tokens": input_tokens,
        "token_limit": limit,
        "token_ratio": token_ratio,
        "cost_usd": cost,
        "budget_usd": BUDGET_USD,
        "cost_ratio": cost_ratio,
        "blocked": blocked,
        "block_reason": reason,
        "heat": max(token_ratio, cost_ratio),
    }


def _positive(raw, fallback: int) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return fallback
    return n if n > 0 else fallback
