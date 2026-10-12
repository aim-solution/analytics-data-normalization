"""Межа ринку: префікси УКТЗЕД і ключові слова в описі."""
from __future__ import annotations

from adn.market import Market


def _hs(v) -> str:
    if v is None:
        return ""
    try:
        return str(int(float(v)))
    except (TypeError, ValueError):
        return str(v).strip()


def drop_reason(description: str, hs_code, market: Market) -> str | None:
    """None — рядок у ринку. Інакше причина відсіву."""
    hs = _hs(hs_code)
    text = str(description or "")
    if market.hs_prefixes:
        if not hs:
            return "немає коду УКТЗЕД"
        if not any(hs.startswith(p) for p in market.hs_prefixes):
            return f"HS {hs} поза списком"
    if market.include_rx and not market.include_rx.search(text):
        return "немає ключового слова ринку"
    if market.exclude_rx:
        m = market.exclude_rx.search(text)
        if m:
            return f"негативне правило: {m.group(0)}"
    return None


def hs_norm(hs_code) -> str:
    return _hs(hs_code)
