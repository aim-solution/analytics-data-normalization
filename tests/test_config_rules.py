from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest

from adn.config import ConfigError, load_config
from adn.rules import (
    EMPTY_VALUE,
    PatternError,
    PatternList,
    ValuePatterns,
    check_pattern,
    clean_pattern,
    extract_values,
    literal_pattern,
    match_mask,
    mixed_numbers,
)


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_config_loads_free_and_closed_fields(tmp_path: Path) -> None:
    cfg = load_config(
        write(tmp_path, 'name: A\ndescription: B\nfields:\n  "x": "hint"\n  "y": [a, b]\n'),
        require_fields=True,
    )
    free, closed = cfg.field_specs()
    assert not free.is_closed
    assert free.hint == "hint"
    assert closed.is_closed
    assert closed.canonical(" A ") == "a"
    assert closed.canonical("z") is None


@pytest.mark.parametrize(
    "body, fragment",
    [
        ("name: A\ndescription: B\nfeilds: {}\n", "feilds"),  # друкарська помилка в ключі
        ("name: A\n", "description"),
        ("name: A\ndescription: B\nfields:\n  include: x\n", "зарезервована"),
        ("name: A\ndescription: B\nfields:\n  y: [a, A]\n", "повторюються"),
        ("name: A\ndescription: B\nfields:\n  y: []\n", "порожній"),
    ],
)
def test_config_rejects_bad_input(tmp_path: Path, body: str, fragment: str) -> None:
    with pytest.raises(ConfigError, match=fragment):
        load_config(write(tmp_path, body))


def test_config_requires_fields_for_parse(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="fields"):
        load_config(write(tmp_path, "name: A\ndescription: B\n"), require_fields=True)


@pytest.mark.parametrize("bad", ["(unclosed", "(?=look)ahead", "", "   ", "(?i)", ".*", "a|"])
def test_check_pattern_rejects(bad: str) -> None:
    with pytest.raises(PatternError):
        check_pattern(bad)


def test_check_pattern_accepts_and_strips_leading_ci_flag() -> None:
    assert clean_pattern(" (?i)(?i)корм\\w* ") == r"корм\w*"
    check_pattern(r"(?i)корм\w*")
    assert match_mask(pl.Series(["КОРМ сухий", "інше"]), r"корм\w*").to_list() == [True, False]


def test_literal_pattern_matches_only_exact_text() -> None:
    text = "Набір (3+1) 5.5 кг [A-B] $ ^"
    series = pl.Series([text, text + " ще", "інше"])
    assert match_mask(series, literal_pattern(text)).to_list() == [True, False, False]


def test_extract_values_assigns_concrete_value() -> None:
    texts = pl.Series(["пакет 400 г", "пакет 0,4 кг", "пакет 1,5 кг", "без ваги"])
    pattern = r"\b(?:400\s*г|0[.,]4\s*кг)\b"
    assert extract_values(texts, pattern, "0.4 кг").to_list() == ["0.4 кг", "0.4 кг", None, None]
    assert extract_values(texts, r"пакет", "ціна $5").to_list() == ["ціна $5", "ціна $5", "ціна $5", None]


def test_mixed_numbers_detects_distinct_numeric_matches() -> None:
    texts = pl.Series(["пакет 400 г", "пакет 85 г", "без ваги"])
    assert mixed_numbers(texts, r"\d+\s*г") == ["400 г", "85 г"]
    assert mixed_numbers(texts, r"400\s*г") == []


def test_pattern_files_roundtrip_and_validate(tmp_path: Path) -> None:
    inc = PatternList(tmp_path / "include_patterns.yml")
    inc.add(r"(?i)корм\w*")
    inc.add(r"корм\w*")  # дубль після очищення (?i) ігнорується
    assert PatternList(inc.path).load().items == [r"корм\w*"]

    vp = ValuePatterns(tmp_path / "patterns.yml")
    vp.add("тип", "сухий", "сухий")
    vp.add("тип", "вологий", "волог\\w*")
    vp.add("тип", "сухий", "dry")
    vp.add("тип", EMPTY_VALUE, "набір")
    loaded = ValuePatterns(vp.path).load()
    assert loaded.rules("тип") == [
        ("сухий", "сухий"),
        ("dry", "сухий"),
        ("волог\\w*", "вологий"),
        ("набір", EMPTY_VALUE),
    ]

    inc.path.write_text("- '(broken'\n", encoding="utf-8")
    with pytest.raises(PatternError, match=r"include_patterns\.yml"):
        PatternList(inc.path).load()
