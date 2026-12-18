from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest

from adn.config import ConfigError, FieldKind, MarketConfig, load_config
from adn.engine import fragments
from adn.rules import (
    EMPTY_VALUE,
    PatternError,
    PatternList,
    ValuePatterns,
    canonical_number,
    capture_groups,
    check_pattern,
    clean_pattern,
    extract_values,
    fill_template,
    is_bulky_pattern,
    literal_pattern,
    match_mask,
    scaled_template,
)
from adn.schemas import ExtractAnswer, FilterAnswer, parse_answer

TEMPLATES = Path("src/adn/templates/configs/examples")


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_thermal_insulation_example_config_loads() -> None:
    cfg = load_config(TEMPLATES / "customs" / "thermal-insulation.config.yaml", require_fields=True)
    assert cfg.name == "Теплоізоляційні матеріали"
    specs = {s.name: s for s in cfg.field_specs()}
    assert list(specs) == ["тип", "форма", "Brand", "Subbrand", "товщина", "густина", "розміри"]
    assert specs["тип"].kind is FieldKind.ENUM and specs["тип"].hint
    assert specs["Brand"].kind is FieldKind.TEXT
    assert specs["товщина"].is_measure and specs["густина"].is_measure
    # Товщина — з розмірів виробу, а не з тексту; коди УКТЗЕД звужують filter.
    assert specs["товщина"].is_derived and specs["товщина"].source == "розміри"
    assert not specs["розміри"].is_derived
    assert cfg.codes == ["6806", "701980", "392111", "392590"]


@pytest.mark.parametrize("source", ["customs", "pdv"])
def test_advertising_sheets_example_config_loads(source: str) -> None:
    cfg = load_config(TEMPLATES / source / "advertising-sheets.config.yaml", require_fields=True)
    specs = {s.name: s for s in cfg.field_specs()}
    extra = ["кг", "м²"] if source == "customs" else []
    assert list(specs) == ["тип", "Brand", "товщина", "розміри", *extra]
    assert specs["тип"].kind is FieldKind.ENUM and len(specs["тип"].values) == 12
    assert specs["товщина"].is_measure and specs["товщина"].source == "розміри"
    assert all(specs[name].is_measure for name in extra)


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


def test_config_loads_measure_field(tmp_path: Path) -> None:
    cfg = load_config(
        write(
            tmp_path,
            "name: A\ndescription: B\nfields:\n"
            "  товщина:\n    type: measure\n    hint: одна товщина в мм, наприклад 100 мм\n",
        ),
        require_fields=True,
    )
    spec = cfg.field_specs()[0]
    assert spec.is_measure
    assert not spec.is_closed
    assert "мм" in spec.hint


@pytest.mark.parametrize(
    "body, fragment",
    [
        ("name: A\ndescription: B\nfeilds: {}\n", "feilds"),  # друкарська помилка в ключі
        ("name: A\n", "description"),
        ("name: A\ndescription: B\nfields:\n  include: x\n", "зарезервована"),
        ("name: A\ndescription: B\nfields:\n  y: [a, A]\n", "повторюються"),
        ("name: A\ndescription: B\nfields:\n  y: []\n", "порожній"),
        ("name: A\ndescription: B\nfields:\n  y:\n    type: brand\n    hint: x\n", "measure"),
        ("name: A\ndescription: B\nfields:\n  y:\n    type: measure\n", "hint"),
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


def test_short_exact_is_not_bulky_but_declaration_copy_is() -> None:
    assert not is_bulky_pattern(r"\bULTRAWOOL\b")
    assert not is_bulky_pattern("^печиво паштет$")
    dump = "Плити " + "хімічний склад оксид кремнію " * 8 + "ULTRAWOOL"
    assert is_bulky_pattern(literal_pattern(dump))
    assert is_bulky_pattern(dump)


def test_extract_values_assigns_concrete_value() -> None:
    texts = pl.Series(["пакет 400 г", "пакет 0,4 кг", "пакет 1,5 кг", "без ваги"])
    pattern = r"\b(?:400\s*г|0[.,]4\s*кг)\b"
    assert extract_values(texts, pattern, "0.4 кг").to_list() == ["0.4 кг", "0.4 кг", None, None]
    assert extract_values(texts, r"пакет", "ціна $5").to_list() == ["ціна $5", "ціна $5", "ціна $5", None]


def test_scaled_template_converts_captured_number() -> None:
    template = scaled_template("{} кг", 0.001)
    assert template == "{}*0.001 кг"
    assert fill_template(template, "500") == "0.5 кг"
    assert fill_template("{} мм", "3,50") == "3.5 мм"
    texts = pl.Series(["снек 500 г", "корм 85 г і 85 г", "лист 3 мм та 3050 мм", "без ваги"])
    assert extract_values(texts, r"(\d+)\s*г", template).to_list() == ["0.5 кг", "0.085 кг", None, None]
    # Кілька різних чисел у рядку — значення неоднозначне, рядок цим шаблоном не вирішується.
    assert extract_values(texts, r"(\d+)\s*мм", "{} мм").to_list() == [None, None, None, None]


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


def test_json_backspace_in_pattern_is_read_as_word_boundary() -> None:
    # Модель пише `\b` у JSON без подвоєння: JSON читає це як backspace (U+0008).
    raw = '{"pattern": "\\\\bгустина\\b.*90\\b", "value": "90"}'
    assert parse_answer(ExtractAnswer, raw).pattern == r"\bгустина\b.*90\b"
    answer = parse_answer(FilterAnswer, '{"include_pattern": "\\bскло", "exclude_pattern": null}')
    assert answer.pattern == r"\bскло"


def test_capture_group_helpers() -> None:
    assert capture_groups(r"(?:a|b)(\d+(?:[.,]\d+)?)\s*мм") == 1
    assert capture_groups(r"[(]x\(\d+\)") == 0
    assert capture_groups(r"(a)(?P<n>b)") == 2
    assert [canonical_number(x) for x in ["050", "7,50", "12.0", ".75", "x", None]] == [
        "50",
        "7.5",
        "12",
        "0.75",
        None,
        None,
    ]
    texts = pl.Series(["1200x600x050мм", "1200x600 мм"])
    assert extract_values(texts, r"\d+x\d+x(\d+)мм", "{} мм").to_list() == ["50 мм", None]


def test_command_model_overrides_default_model() -> None:
    from adn.settings import LLMSettings

    settings = LLMSettings(_env_file=None, LLM_MODEL="base", LLM_MODEL_PARSE="strong", LLM_MODEL_SPLIT=" ")
    assert settings.for_command("parse").model == "strong"
    assert settings.for_command("split").model == "base"  # порожнє значення — основна модель
    assert settings.for_command("filter").model == "base"


def test_output_limit_adds_thinking_on_top_of_answer() -> None:
    """Роздуми входять у ліміт Gemini: без запасу вони з'їдають відповідь, і JSON обривається."""
    from adn.llm import DYNAMIC_THINKING_RESERVE, output_limit
    from adn.settings import LLMSettings

    def limit(thinking: str, answer: int | None = None) -> int:
        settings = LLMSettings(_env_file=None, LLM_MAX_OUTPUT_TOKENS="512", LLM_THINKING_BUDGET=thinking)
        return output_limit(settings, answer)

    assert limit("1024") == 512 + 1024
    assert limit("1024", answer=2048) == 2048 + 1024  # split просить більше на сам JSON
    assert limit("0") == 512
    assert limit("-1") == 512 + DYNAMIC_THINKING_RESERVE
    assert limit("") == 512 + DYNAMIC_THINKING_RESERVE  # не передано — модель думає як завжди


def test_truncated_answer_is_retried_once_with_doubled_limit() -> None:
    from types import SimpleNamespace

    from google.genai import types
    from pydantic import BaseModel

    from adn.llm import GeminiClient, Usage
    from adn.settings import LLMSettings

    limits: list[int] = []

    def generate_content(*, model: str, contents: str, config: object) -> object:
        limits.append(config.max_output_tokens)  # type: ignore[attr-defined]
        reason = types.FinishReason.MAX_TOKENS if len(limits) == 1 else types.FinishReason.STOP
        text = '{"wrong' if len(limits) == 1 else '{"wrong": []}'
        return SimpleNamespace(
            candidates=[SimpleNamespace(finish_reason=reason)], text=text, usage_metadata=None
        )

    client = object.__new__(GeminiClient)
    client._types = types
    client.settings = LLMSettings(_env_file=None, LLM_MAX_OUTPUT_TOKENS="512", LLM_THINKING_BUDGET="1024")
    client.model = "fake"
    client.usage = Usage()
    client._client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))

    class Answer(BaseModel):
        wrong: list[int] = []

    assert client.generate(system="s", prompt="p", schema=Answer) == '{"wrong": []}'
    assert limits == [1536, 3072]
    assert client.usage.calls == 2


def test_cost_needs_prices():
    from adn.llm import Usage

    usage = Usage()
    usage.add(input_tokens=1_000_000, output_tokens=500_000, thinking_tokens=500_000)
    assert usage.cost(None, None) is None
    assert usage.cost(0.30, 2.50) == 0.30 + 2.50


def test_fragments_show_whole_matched_word_far_into_row():
    # Конфлікт у довгому описі: модель має бачити слово, яке зачепив патерн, а не початок рядка.
    row = "Загальне митне формулювання. " * 10 + "з поліетилентерефталату PET 0,5 мм"
    [shown] = fragments(pl.Series([row]), r"\bполіетил\w*")
    assert "поліетилентерефталату" in shown
    assert shown.startswith("…")


def test_codes_are_digit_prefixes() -> None:
    market = MarketConfig.model_validate({"name": "A", "description": "B", "codes": [2309, "6806.10"]})
    assert market.codes == ["2309", "680610"]
    with pytest.raises(ValueError):
        MarketConfig.model_validate({"name": "A", "description": "B", "codes": ["—"]})
