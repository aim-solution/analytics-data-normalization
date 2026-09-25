"""Ліміт вхідних токенів партії LLM."""
from normalizer.llm_budget import (
    BUDGET_USD,
    assess_prompt,
    estimate_tokens,
    heat_style,
    resolve_input_limit,
)


def test_cyrillic_costs_more_tokens_than_latin():
    latin = estimate_tokens("a" * 40)
    cyr = estimate_tokens("а" * 40)
    assert latin == 10
    assert cyr == 20


def test_flag_cannot_exceed_ceiling():
    limit, ceiling, note = resolve_input_limit(90_000, default=8_000, ceiling=40_000)
    assert limit == 40_000
    assert ceiling == 40_000
    assert "урізано" in note
    limit, _, note = resolve_input_limit(12_000, default=8_000, ceiling=40_000)
    assert limit == 12_000
    assert note is None
    limit, _, note = resolve_input_limit(None, default=8_000, ceiling=40_000)
    assert limit == 8_000
    assert note is None


def test_default_feed_batch_is_green_and_under_budget():
    # 6 коротких промптів ~2.4 тис. токенів — те, що вже міряли на кормах.
    info = assess_prompt(2_400, 6, 8_000)
    assert not info["blocked"]
    assert info["cost_usd"] < BUDGET_USD
    assert heat_style(info["token_ratio"]) == "green"
    assert heat_style(info["cost_ratio"]) == "green"


def test_over_token_limit_blocks_even_if_cheap():
    info = assess_prompt(9_000, 6, 8_000)
    assert info["blocked"]
    assert "ліміт" in info["block_reason"]
    assert heat_style(info["token_ratio"]) == "red"


def test_cost_ceiling_blocks_a_huge_batch():
    info = assess_prompt(2_000, 200, 40_000)
    assert info["blocked"]
    assert info["cost_usd"] > BUDGET_USD
    assert heat_style(info["cost_ratio"]) == "red"
