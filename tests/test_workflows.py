from __future__ import annotations

from pathlib import Path

import polars as pl
from conftest import FakeLLM

from adn.config import MarketConfig
from adn.engine import LoopOptions, PickStrategy, StepEvent
from adn.filtering import filter_rows
from adn.parsing import parse_fields
from adn.prompts import extract_system
from adn.rules import PatternList, ValuePatterns

COLUMN = "Номенклатура"


def filter_responder(row: str, prompt: str) -> dict:
    if "корм" in row.lower():
        return {"include_pattern": r"корм\w*", "exclude_pattern": None}
    return {"include_pattern": None, "exclude_pattern": r"достав\w*|послуг\w*"}


def run_filter(frame, config, llm, tmp_path, *, options=LoopOptions(), on_step=None):
    include = PatternList(tmp_path / "include_patterns.yml").load()
    exclude = PatternList(tmp_path / "exclude_patterns.yml").load()
    return filter_rows(frame, COLUMN, config, llm, include, exclude, options, on_step)


def test_filter_generalises_and_marks_rows(frame, config, tmp_path: Path) -> None:
    llm = FakeLLM(filter_responder)
    events: list[StepEvent] = []
    result = run_filter(frame, config, llm, tmp_path, on_step=events.append)

    assert result.frame["include"].to_list() == [True, True, True, True, False, False, False, False]
    # 4 унікальні описи, але лише 2 виклики: патерни закривають схожі рядки.
    assert llm.usage.calls == 2
    assert [e.kind for e in events] == ["include", "exclude"]
    assert [e.rows for e in events] == [4, 2]
    assert result.stats.included == 4
    assert result.stats.blank == 2
    assert result.stats.undecided == 0
    assert (tmp_path / "include_patterns.yml").is_file()
    assert (tmp_path / "exclude_patterns.yml").is_file()
    # Вихідні колонки не зачеплені.
    assert result.frame["id"].to_list() == list(range(1, 9))
    assert events[-1].remaining_rows == 0


def test_rerun_resumes_from_saved_patterns_without_llm(frame, config, tmp_path: Path) -> None:
    run_filter(frame, config, FakeLLM(filter_responder), tmp_path)
    second = FakeLLM(lambda row, prompt: (_ for _ in ()).throw(AssertionError("LLM не потрібна")))
    result = run_filter(frame, config, second, tmp_path)
    assert second.usage.calls == 0
    assert result.stats.included == 4


def test_max_calls_zero_leaves_rows_undecided(frame, config, tmp_path: Path) -> None:
    llm = FakeLLM(filter_responder)
    result = run_filter(frame, config, llm, tmp_path, options=LoopOptions(max_calls=0))
    assert llm.usage.calls == 0
    assert result.stats.undecided == 6  # 8 рядків мінус 2 порожні
    assert result.frame["include"].null_count() == 6


def test_exclude_wins_over_include(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Корм акція", "Корм звичайний"]})
    PatternList(tmp_path / "include_patterns.yml").add(r"корм")
    PatternList(tmp_path / "exclude_patterns.yml").add(r"акці")
    llm = FakeLLM(filter_responder)
    result = run_filter(frame, config, llm, tmp_path)
    assert result.frame["include"].to_list() == [False, True]
    assert llm.usage.calls == 0


def test_invalid_answer_is_retried_with_feedback(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Корм Alpha"]})
    answers = iter(
        [
            {"include_pattern": r"немає такого", "exclude_pattern": None},  # не збігається з рядком
            "це не JSON",
            {"include_pattern": None, "exclude_pattern": None},  # немає рішення
            {"include_pattern": r"alpha", "exclude_pattern": None},
        ]
    )
    llm = FakeLLM(lambda row, prompt: next(answers))
    result = run_filter(frame, config, llm, tmp_path, options=LoopOptions(retries=3))
    assert result.frame["include"].to_list() == [True]
    assert llm.usage.calls == 4
    assert "REJECTED" in llm.prompts[1]
    assert "не збігається" in llm.prompts[1]


def test_bad_pattern_falls_back_to_exact_match(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Корм Alpha (2+1)", "Корм Beta"]})
    llm = FakeLLM(lambda row, prompt: {"include_pattern": "(broken", "exclude_pattern": None})
    result = run_filter(frame, config, llm, tmp_path, options=LoopOptions(retries=0))
    assert result.frame["include"].to_list() == [True, True]
    saved = PatternList(tmp_path / "include_patterns.yml").load().items
    assert len(saved) == 2  # по одному точному патерну на кожен рядок
    assert all(p.startswith("^") for p in saved)


def test_unusable_answer_is_given_up_not_looped(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Рядок А", "Рядок Б"]})
    llm = FakeLLM(lambda row, prompt: "сміття")
    events: list[StepEvent] = []
    result = run_filter(frame, config, llm, tmp_path, options=LoopOptions(retries=1), on_step=events.append)
    assert [e.kind for e in events] == ["failed", "failed"]
    assert llm.usage.calls == 4
    assert result.stats.undecided == 2


def test_pick_frequent_takes_biggest_description_first(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Рідкісний", "Частий", "Частий", "Частий"]})
    seen: list[str] = []

    def responder(row: str, prompt: str) -> dict:
        seen.append(row)
        return {"include_pattern": None, "exclude_pattern": row.lower()}

    assert LoopOptions().pick is PickStrategy.FREQUENT
    run_filter(frame, config, FakeLLM(responder), tmp_path)
    assert seen == ["Частий", "Рідкісний"]


def test_similar_rows_are_shown_as_context(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Корм Alpha 400 г", "Корм Alpha 800 г", "Послуги"]})
    llm = FakeLLM(filter_responder)
    run_filter(frame, config, llm, tmp_path, options=LoopOptions(examples=2))
    assert "SIMILAR ROWS" in llm.prompts[0]
    assert "Корм Alpha 800 г" in llm.prompts[0]
    run_filter(frame, config, llm, tmp_path / "x", options=LoopOptions(examples=0))
    assert "SIMILAR ROWS" not in llm.prompts[-1]


# ── parse ────────────────────────────────────────────────────────────────────


def test_parse_fills_fields_only_for_included_rows(frame, config, tmp_path: Path) -> None:
    filtered = run_filter(frame, config, FakeLLM(filter_responder), tmp_path).frame
    calls: list[str] = []

    class PerField(FakeLLM):
        """Визначає, про яку характеристику питають, за system-промптом."""

        field = ""

        def generate(self, *, system: str, prompt: str, schema: type) -> str:
            self.field = next(f for f in ("бренд", "вага", "тип") if f"TARGET CHARACTERISTIC: {f}" in system)
            return super().generate(system=system, prompt=prompt, schema=schema)

    def by_field(row: str, prompt: str) -> dict:
        calls.append(llm.field)
        low = row.lower()
        if llm.field == "бренд":
            brand = "Alpha" if "alpha" in low else "Beta"
            return {"pattern": brand.lower(), "value": brand}
        if llm.field == "вага":
            if "400" in low:
                return {"pattern": r"\b400\s*г\b", "value": "0.4 кг"}
            if "1,5" in low:
                return {"pattern": r"\b1[.,]5\s*кг\b", "value": "1.5 кг"}
            return {"pattern": r"\b85\s*г\b", "value": "0.085 кг"}
        dry = "сух" in low
        return {
            "pattern": "сух\\w*" if dry else "волог\\w*",
            "value": "сухий" if dry else "ВОЛОГИЙ",  # регістр нормалізується до переліку
        }

    llm = PerField(by_field)
    patterns = ValuePatterns(tmp_path / "patterns.yml").load()
    result = parse_fields(filtered, COLUMN, config, llm, patterns, LoopOptions())

    out = result.frame
    assert out["бренд"].to_list() == ["Alpha", "Alpha", "Beta", "Beta", None, None, None, None]
    assert out["вага"].to_list() == ["0.4 кг", "1.5 кг", "0.085 кг", "0.085 кг", None, None, None, None]
    assert out["тип"].to_list() == ["сухий", "сухий", "вологий", "вологий", None, None, None, None]
    assert result.scope_rows == 4
    assert {s.name: s.undecided for s in result.stats} == {"бренд": 0, "вага": 0, "тип": 0}

    saved = ValuePatterns(patterns.path).load()
    assert set(saved.data["тип"]) == {"сухий", "вологий"}
    assert saved.data["вага"] == {
        "0.4 кг": [r"\b400\s*г\b"],
        "1.5 кг": [r"\b1[.,]5\s*кг\b"],
        "0.085 кг": [r"\b85\s*г\b"],
    }


def test_parse_rejects_values_outside_closed_list(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Корм сухий"]})
    answers = iter(
        [
            {"pattern": "сух", "value": "напіввологий"},  # поза переліком
            {"pattern": "сух", "value": "сухий; вологий"},  # кілька значень дозволено
        ]
    )
    llm = FakeLLM(lambda row, prompt: next(answers))
    only_type = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"тип": ["вологий", "сухий"]}}
    )
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    result = parse_fields(frame, COLUMN, only_type, llm, patterns, LoopOptions())
    assert "дозволеному переліку" in llm.prompts[1]
    assert result.frame["тип"].to_list() == ["вологий; сухий"]  # порядок — як у конфігу


def test_parse_null_value_closes_rows_without_filling(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Набір А", "Набір Б"]})
    llm = FakeLLM(lambda row, prompt: {"pattern": "набір", "value": None})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"бренд": "торгова марка"}}
    )
    result = parse_fields(frame, COLUMN, spec, llm, ValuePatterns(tmp_path / "patterns.yml"), LoopOptions())
    assert llm.usage.calls == 2  # порожнє значення не узагальнюється: по виклику на кожен рядок
    assert result.frame["бренд"].null_count() == 2
    assert result.stats[0].empty == 2
    assert result.stats[0].undecided == 0


def test_parse_row_without_usable_pattern_gets_exact_match_with_empty_value(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Товар А", "Товар Б"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"призначення": ["кіт", "собака"]}}
    )
    llm = FakeLLM(lambda row, prompt: {"pattern": "(", "value": "ховрах"})
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    events: list[StepEvent] = []
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions(retries=0), events.append)
    assert [e.kind for e in events] == ["fallback", "fallback"]
    assert result.stats[0].undecided == 0
    assert result.frame["призначення"].null_count() == 2
    assert len(patterns.data["призначення"][""]) == 2


def test_include_scope_accepts_text_flags_and_rejects_empty_scope() -> None:
    import pytest

    from adn.parsing import include_scope

    frame = pl.DataFrame({"include": ["TRUE", "false", "так", None, "include"]})
    assert include_scope(frame).to_list() == [True, False, True, False, True]
    assert include_scope(pl.DataFrame({"a": [1]})) is None
    with pytest.raises(ValueError, match="немає жодного рядка"):
        include_scope(pl.DataFrame({"include": [False, None]}))


def test_null_answer_is_stored_as_exact_row_not_as_model_pattern(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["AnimAll Snack", "AnimAll Snack dog"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "dog — це собака", "fields": {"призначення": ["кіт", "собака"]}}
    )

    def respond(row: str, prompt: str) -> dict:
        if row.endswith("dog"):
            return {"pattern": r"\bdog\b", "value": "собака"}
        return {"pattern": "AnimAll Snack", "value": None}

    patterns = ValuePatterns(tmp_path / "patterns.yml")
    result = parse_fields(frame, COLUMN, spec, FakeLLM(respond), patterns, LoopOptions())
    assert result.frame["призначення"].to_list() == [None, "собака"]
    assert patterns.data["призначення"][""] == ["^AnimAll Snack$"]


def test_empty_value_never_beats_concrete_value(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Snack mix", "Snack dog", "Корм Dog"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"призначення": ["кіт", "собака"]}}
    )
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    # порожнє значення стоїть у файлі першим і широке, але конкретне значення сильніше
    patterns.add("призначення", "", "snack")
    patterns.add("призначення", "собака", r"\bdog\b")
    llm = FakeLLM(lambda row, prompt: (_ for _ in ()).throw(AssertionError("LLM не потрібна")))
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions())
    assert result.frame["призначення"].to_list() == [None, "собака", "собака"]


def test_concrete_pattern_found_later_overrides_weak_empty_rows(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Snack mix", "Snack dog"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "dog — це собака", "fields": {"призначення": ["кіт", "собака"]}}
    )

    def respond(row: str, prompt: str) -> dict:
        if "dog" in row:
            return {"pattern": r"\bdog\b", "value": "собака"}
        return {"pattern": "snack", "value": None}

    llm = FakeLLM(respond)
    result = parse_fields(frame, COLUMN, spec, llm, ValuePatterns(tmp_path / "p.yml"), LoopOptions())
    # «Snack dog» закрито слабким порожнім правилом і не потрапляє до LLM; але вже збережені
    # правила з конкретним значенням його перекривають при повторі.
    again = parse_fields(frame, COLUMN, spec, llm, ValuePatterns(tmp_path / "p.yml").load(), LoopOptions())
    assert again.frame["призначення"].to_list() == result.frame["призначення"].to_list()


def test_parse_replay_is_deterministic_and_resumable(frame, config, tmp_path: Path) -> None:
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    patterns.add("бренд", "Alpha", "alpha")
    patterns.add("бренд", "Beta", "beta")
    only_brand = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"бренд": "торгова марка"}}
    )
    llm = FakeLLM(lambda row, prompt: (_ for _ in ()).throw(AssertionError("LLM не потрібна")))
    result = parse_fields(
        frame.filter(pl.col(COLUMN).str.contains("(?i)корм").fill_null(False)),
        COLUMN,
        only_brand,
        llm,
        ValuePatterns(patterns.path).load(),
        LoopOptions(),
    )
    assert result.frame["бренд"].to_list() == ["Alpha", "Alpha", "Beta", "Beta"]
    assert llm.usage.calls == 0


def test_parse_only_unknown_field_is_an_error(frame, config, tmp_path: Path) -> None:
    import pytest

    with pytest.raises(ValueError, match="Невідомі"):
        parse_fields(
            frame,
            COLUMN,
            config,
            FakeLLM(lambda r, p: {}),
            ValuePatterns(tmp_path / "p.yml"),
            LoopOptions(),
            only=["нема"],
        )


def test_exclude_that_contradicts_confirmed_include_is_sent_back(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Корм Alpha в пакеті", "Пакет поліетиленовий"]})
    answers = iter(
        [
            {"include_pattern": "корм", "exclude_pattern": None},
            {"include_pattern": None, "exclude_pattern": "пакет"},  # зачепить «Корм … в пакеті»
            {"include_pattern": None, "exclude_pattern": "поліетилен"},
        ]
    )
    llm = FakeLLM(lambda row, prompt: next(answers))
    result = run_filter(frame, config, llm, tmp_path)
    assert result.frame["include"].to_list() == [True, False]
    assert llm.usage.calls == 3
    assert "ОБ'ЄКТ ДОСЛІДЖЕННЯ" in llm.prompts[2]
    assert "Корм Alpha в пакеті" in llm.prompts[2]


def test_include_that_contradicts_confirmed_exclude_is_sent_back(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Шампунь Alpha для котів", "Корм Alpha для котів"]})
    answers = iter(
        [
            {"include_pattern": None, "exclude_pattern": "шампун"},
            {"include_pattern": "alpha", "exclude_pattern": None},  # занадто широкий: зачепить шампунь
            {"include_pattern": r"корм\s+alpha", "exclude_pattern": None},
        ]
    )
    llm = FakeLLM(lambda row, prompt: next(answers))
    result = run_filter(frame, config, llm, tmp_path)
    assert result.frame["include"].to_list() == [False, True]
    assert llm.usage.calls == 3
    assert "ВИКЛЮЧЕНО" in llm.prompts[2]
    assert "Шампунь Alpha для котів" in llm.prompts[2]


def test_unique_assign_ignores_pattern_order_and_reasks_unmatched(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["печиво для собак", "паштет яловичий", "миска металева"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "печиво це сухий", "fields": {"тип": ["вологий", "сухий"]}}
    )
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    patterns.add("тип", "вологий", "паштет")  # раніше у файлі, але не збігається з «печиво»
    patterns.add("тип", "сухий", "печиво")
    seen: list[str] = []

    def respond(row: str, prompt: str) -> dict:
        seen.append(row)
        return {"pattern": "миска", "value": None}

    result = parse_fields(frame, COLUMN, spec, FakeLLM(respond), patterns, LoopOptions(retries=0))
    assert result.frame["тип"].to_list() == ["сухий", "вологий", None]
    assert seen == ["миска металева"]


def test_conflicting_patterns_are_reasked_instead_of_first_match(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["печиво паштет", "печиво сухе"]})
    spec = MarketConfig.model_validate(
        {
            "name": "A",
            "description": "паштет це вологий, печиво це сухий",
            "fields": {"тип": ["вологий", "сухий"]},
        }
    )
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    patterns.add("тип", "вологий", "паштет")
    patterns.add("тип", "сухий", "печиво")
    seen: list[str] = []

    def respond(row: str, prompt: str) -> dict:
        seen.append(row)
        return {"pattern": "паштет", "value": "вологий"}

    result = parse_fields(frame, COLUMN, spec, FakeLLM(respond), patterns, LoopOptions())
    assert seen == ["печиво паштет"]
    assert result.frame["тип"].to_list() == ["вологий", "сухий"]
    assert "^печиво паштет$" in patterns.data["тип"]["вологий"]


def test_closed_null_is_retried_then_stored_as_exact_empty(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Пакет білий"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "печиво це сухий корм", "fields": {"тип": ["вологий", "сухий"]}}
    )
    llm = FakeLLM(lambda row, prompt: {"pattern": "пакет", "value": None})
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions(retries=2))
    assert llm.usage.calls == 2
    assert "знову поверни null" in llm.prompts[-1]
    assert result.frame["тип"].to_list() == [None]
    assert patterns.data["тип"][""] == ["^Пакет білий$"]


def test_closed_field_prompt_uses_market_description_as_classifier() -> None:
    config = MarketConfig.model_validate(
        {
            "name": "Корми",
            "description": "печиво і snack — це сухий корм",
            "fields": {"тип": ["вологий", "сухий"]},
        }
    )
    system = extract_system(config, config.field_specs()[0])
    assert "печиво і snack — це сухий корм" in system
    assert "classifier" in system
    assert "Do not guess" in system
    assert "description itself names" in system
    assert "dose" not in system
    assert "logo" not in system


def test_numeric_value_is_rejected_when_pattern_matches_different_numbers(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Пакет 3 кг", "Пакет 80 г"]})
    answers = iter(
        [
            {"pattern": r"(\d+)\s*(кг|г)", "value": "3 кг"},  # зачепить і 3 кг, і 80 г
            {"pattern": r"\b3\s*кг\b", "value": "3 кг"},
            {"pattern": r"\b80\s*г\b", "value": "0.08 кг"},
        ]
    )
    llm = FakeLLM(lambda row, prompt: next(answers))
    spec = MarketConfig.model_validate({"name": "A", "description": "B", "fields": {"вага": "вага"}})
    result = parse_fields(frame, COLUMN, spec, llm, ValuePatterns(tmp_path / "patterns.yml"), LoopOptions())
    assert "різними числами" in llm.prompts[1]
    assert result.frame["вага"].to_list() == ["3 кг", "0.08 кг"]
    assert llm.usage.calls == 3


def test_non_numeric_or_closed_value_ignores_numbers_in_pattern(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Корм сухий 400 г", "Корм сухий 800 г"]})
    llm = FakeLLM(lambda row, prompt: {"pattern": r"сухий\s+\d+\s*г", "value": "сухий"})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"тип": ["вологий", "сухий"]}}
    )
    result = parse_fields(frame, COLUMN, spec, llm, ValuePatterns(tmp_path / "patterns.yml"), LoopOptions())
    assert result.frame["тип"].to_list() == ["сухий", "сухий"]
    assert llm.usage.calls == 1


def test_literal_value_is_fine_when_matches_share_the_same_number(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Пакет 400 г сухий", "Пакет 400 г вологий", "Пакет 85 г"]})
    answers = iter(
        [
            {"pattern": r"400\s*г", "value": "0.4 кг"},
            {"pattern": r"85\s*г", "value": "0.085 кг"},
        ]
    )
    llm = FakeLLM(lambda row, prompt: next(answers))
    spec = MarketConfig.model_validate({"name": "A", "description": "B", "fields": {"вага": "вага"}})
    result = parse_fields(frame, COLUMN, spec, llm, ValuePatterns(tmp_path / "patterns.yml"), LoopOptions())
    assert result.frame["вага"].to_list() == ["0.4 кг", "0.4 кг", "0.085 кг"]
    assert llm.usage.calls == 2


def test_parse_passes_other_fields_and_existing_values_into_prompts(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Alpha Snack паличка", "Beta Crunch кільце"]})
    spec = MarketConfig.model_validate(
        {
            "name": "A",
            "description": "B",
            "fields": {
                "TM": "основний бренд",
                "лінійка": "суб-бренд або серія",
            },
        }
    )
    systems: list[str] = []

    class InspectLLM(FakeLLM):
        def generate(self, *, system: str, prompt: str, schema: type) -> str:
            systems.append(system)
            return super().generate(system=system, prompt=prompt, schema=schema)

    answers = iter(
        [
            {"pattern": "alpha", "value": "Alpha"},
            {"pattern": "beta", "value": "Beta"},
            {"pattern": "snack", "value": "Snack"},
            {"pattern": "crunch", "value": "Crunch"},
        ]
    )
    llm = InspectLLM(lambda row, prompt: next(answers))
    result = parse_fields(frame, COLUMN, spec, llm, ValuePatterns(tmp_path / "patterns.yml"), LoopOptions())
    assert result.frame["TM"].to_list() == ["Alpha", "Beta"]
    assert result.frame["лінійка"].to_list() == ["Snack", "Crunch"]
    # При розборі TM модель бачить у system інше поле («лінійка») і його опис
    assert "OTHER CHARACTERISTICS IN THIS MARKET CONFIG" in systems[0]
    assert "- лінійка: суб-бренд або серія" in systems[0]
    # На другому кроці розбору TM модель бачить уже знайдене значення "Alpha"
    assert "EXISTING VALUES ALREADY EXTRACTED" in llm.prompts[1]
    assert '"Alpha"' in llm.prompts[1]


def test_filter_prompt_follows_the_description_without_item_kinds() -> None:
    from adn.prompts import filter_system

    system = filter_system(MarketConfig.model_validate({"name": "A", "description": "не входить пакування"}))
    assert "не входить пакування" in system
    assert "out of scope" in system
    assert "logo" not in system
    assert "dose" not in system


def test_brand_guess_is_not_stored_or_spread(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Ловіт Блю С, 375г", "Ловіт Блю С великий"]})
    spec = MarketConfig.model_validate(
        {
            "name": "Корми",
            "description": "вологий: паштет. сухий: гранули. кіт: д/к. собака: д/с.",
            "fields": {"тип": ["вологий", "сухий"]},
        }
    )

    def respond(row: str, prompt: str) -> dict:
        if "немає серед ознак" in prompt or "знову поверни null" in prompt:
            return {"pattern": "x", "value": None}
        return {"pattern": "ловіт", "value": "вологий"}

    result = parse_fields(
        frame, COLUMN, spec, FakeLLM(respond), ValuePatterns(tmp_path / "p.yml"), LoopOptions()
    )
    assert result.frame["тип"].to_list() == [None, None]
    assert "вологий" not in result.frame["тип"].drop_nulls().to_list()


def test_quotes_are_not_a_special_case_when_the_description_names_the_word(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Паличка AnimAll Snack", 'Пакет білий з лого "AnimAll Snack"']})
    spec = MarketConfig.model_validate(
        {
            "name": "Корми",
            "description": "snack це сухий корм.",
            "fields": {"тип": ["вологий", "сухий"]},
        }
    )
    patterns = ValuePatterns(tmp_path / "p.yml")
    patterns.add("тип", "сухий", "snack")
    llm = FakeLLM(lambda row, prompt: (_ for _ in ()).throw(AssertionError("LLM не потрібна")))
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions())
    assert result.frame["тип"].to_list() == ["сухий", "сухий"]


def test_lookalike_abbreviation_is_not_evidence(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["ВЕРОВЕД 10ds/дз", "Корм д/с 3 кг"]})
    spec = MarketConfig.model_validate(
        {
            "name": "Корми",
            "description": "собака: д/с, Dog. вологий: паштет.",
            "fields": {"призначення": ["кіт", "собака"]},
        }
    )

    def respond(row: str, prompt: str) -> dict:
        if "д/с" in row:
            return {"pattern": "д/с", "value": "собака"}
        if "немає серед ознак" in prompt or "знову поверни null" in prompt:
            return {"pattern": "x", "value": None}
        return {"pattern": "дз", "value": "собака"}

    result = parse_fields(
        frame, COLUMN, spec, FakeLLM(respond), ValuePatterns(tmp_path / "p.yml"), LoopOptions()
    )
    assert result.frame["призначення"].to_list() == [None, "собака"]


def test_exact_empty_beats_a_later_general_pattern(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Паличка Snack", "Snack пакет"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "snack це сухий", "fields": {"тип": ["вологий", "сухий"]}}
    )
    patterns = ValuePatterns(tmp_path / "p.yml")
    patterns.add("тип", "сухий", "snack")
    patterns.add("тип", "", "^Snack пакет$")
    llm = FakeLLM(lambda row, prompt: (_ for _ in ()).throw(AssertionError("LLM не потрібна")))
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions())
    assert result.frame["тип"].to_list() == ["сухий", None]
