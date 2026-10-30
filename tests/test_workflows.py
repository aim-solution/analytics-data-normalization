from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest
import yaml
from conftest import FakeLLM

from adn.config import FieldSpec, MarketConfig
from adn.engine import (
    JSON_RETRIES,
    CatalogKey,
    ClipMode,
    LoopOptions,
    PickStrategy,
    StepEvent,
    build_catalog,
    clip,
    stabilize,
)
from adn.filtering import filter_rows
from adn.parsing import measure_column, measure_format, measure_number, parse_fields
from adn.prompts import extract_system
from adn.rules import PatternList, RowMarks, ValuePatterns, is_bulky_pattern, narrow_digits, row_key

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
    assert llm.usage.calls == 2 * (1 + 1 + JSON_RETRIES)
    assert result.stats.undecided == 2


def test_truncated_json_is_retried_without_burning_semantic_attempts(config, tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Корм Alpha"]})
    answers = iter(['{"include_pattern": "', {"include_pattern": r"alpha", "exclude_pattern": None}])
    llm = FakeLLM(lambda row, prompt: next(answers))
    result = run_filter(frame, config, llm, tmp_path, options=LoopOptions(retries=0))
    assert result.frame["include"].to_list() == [True]
    assert llm.usage.calls == 2
    assert "невалідний JSON" in llm.prompts[1]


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

        def generate(self, *, system: str, prompt: str, schema: type, **kwargs) -> str:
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


def test_parse_row_without_usable_pattern_stays_undecided(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Товар А", "Товар Б"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"призначення": ["кіт", "собака"]}}
    )
    llm = FakeLLM(lambda row, prompt: {"pattern": "(", "value": "ховрах"})
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    events: list[StepEvent] = []
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions(retries=0), events.append)
    assert [e.kind for e in events] == ["unresolved", "unresolved"]
    # Лог пояснює аналітику, що запропонувала модель, чому відхилено і що буде з рядком.
    assert events[0].row == "Товар А"
    assert events[0].note.splitlines() == [
        "спроба 1: ( → ховрах — «ховрах» немає в переліку значень",
        "рядок лишається без значення; наступний запуск спитає його знову",
    ]
    assert result.stats[0].undecided == 2
    assert result.stats[0].empty == 0
    assert result.frame["призначення"].null_count() == 2
    assert "призначення" not in patterns.data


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
    marks = RowMarks(tmp_path / "rows.yml")
    result = parse_fields(frame, COLUMN, spec, FakeLLM(respond), patterns, LoopOptions(), marks=marks)
    assert result.frame["призначення"].to_list() == [None, "собака"]
    # «значення немає» — хеш рядка в rows.yml, а не regex-копія рядка в patterns.yml
    assert "" not in patterns.data["призначення"]
    assert marks.field_keys("призначення") == {row_key("AnimAll Snack")}
    assert RowMarks(tmp_path / "rows.yml").load().field_keys("призначення") == {row_key("AnimAll Snack")}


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


RECHECK_INCLUDE = "також збігається з рядками, які вже ВИКЛЮЧЕНО"


def test_brand_include_over_excluded_row_is_rechecked_and_narrowed(config, tmp_path: Path) -> None:
    """Бренд ловить і чужі товари: модель бачить виключений шампунь і звужує include до корму."""
    rows = ["Шампунь Alpha для котів", "Корм Alpha для котів", "Іграшка Alpha м'яч", "Корм Alpha для собак"]
    frame = pl.DataFrame({COLUMN: rows})

    def respond(row: str, prompt: str) -> dict:
        if "Шампунь" in row:
            return {"include_pattern": None, "exclude_pattern": r"\bшампун\w*"}
        if "Іграшка" in row:
            return {"include_pattern": None, "exclude_pattern": r"\bіграшк\w*"}
        if RECHECK_INCLUDE in prompt:
            return {"include_pattern": r"\bкорм\s+alpha", "exclude_pattern": None}
        return {"include_pattern": "alpha", "exclude_pattern": None}

    llm = FakeLLM(respond)
    result = run_filter(frame, config, llm, tmp_path)
    assert result.frame["include"].to_list() == [False, True, False, True]
    recheck = [p for p in llm.prompts if RECHECK_INCLUDE in p]
    assert len(recheck) == 1 and "Шампунь Alpha для котів" in recheck[0]
    # Широкий «alpha» не збережено: іграшку вирішила окрема відповідь, а не бренд.
    assert yaml.safe_load((tmp_path / "include_patterns.yml").read_text("utf-8")) == [r"\bкорм\s+alpha"]
    assert llm.usage.calls == 4


def test_item_kind_include_over_narrower_exclude_is_confirmed(config, tmp_path: Path) -> None:
    """«А, але не Б» без lookahead: вид товару + вужчий exclude. Модель підтверджує, exclude сильніший."""
    rows = [
        "Плити мінераловатні IZOVAT sandwich 100",
        "Плити мінераловатні IZOVAT 30",
        "Плити мінераловатні IZOVAT Roof R30",
    ]

    def respond(row: str, prompt: str) -> dict:
        if "sandwich" in row:
            return {"include_pattern": None, "exclude_pattern": r"\bsandwich\b"}
        return {"include_pattern": r"\bмінераловат\w*", "exclude_pattern": None}

    llm = FakeLLM(respond)
    frame = pl.DataFrame({COLUMN: rows})
    result = run_filter(frame, config, llm, tmp_path)
    assert result.frame["include"].to_list() == [False, True, True]
    assert sum(RECHECK_INCLUDE in p for p in llm.prompts) == 1
    assert llm.usage.calls == 3  # exclude + include і одне перепитування
    rerun = run_filter(
        frame, config, FakeLLM(lambda row, prompt: {}), tmp_path, options=LoopOptions(max_calls=0)
    )
    assert rerun.frame["include"].to_list() == [False, True, True]


RECHECK_EXCLUDE = "також виключить ще не розглянуті рядки"


def test_exclude_sweeping_market_like_rows_is_rechecked_and_narrowed(config, tmp_path: Path) -> None:
    """Широкий exclude для іншого товару заодно виключив би рядок, схожий на підтверджений ринок."""
    rows = [
        "Мінеральна вата. Мати з керамічного волокна в рулонах",
        "Профіль віконний з'єднувальний ПВХ",
        "Рулонний матеріал з керамічного волокна, не з'єднаний з іншими матеріалами",
    ]

    def respond(row: str, prompt: str) -> dict:
        if "Мінеральна вата" in row:
            return {"include_pattern": r"мінеральна вата", "exclude_pattern": None}
        if "Профіль" in row:
            narrowed = RECHECK_EXCLUDE in prompt
            return {
                "include_pattern": None,
                "exclude_pattern": r"\bпрофіль віконн\w*" if narrowed else "з'єдн",
            }
        return {"include_pattern": r"керамічн\w* волокн\w*", "exclude_pattern": None}

    llm = FakeLLM(respond)
    result = run_filter(pl.DataFrame({COLUMN: rows}), config, llm, tmp_path)
    assert result.frame["include"].to_list() == [True, False, True]
    recheck = [p for p in llm.prompts if RECHECK_EXCLUDE in p]
    assert len(recheck) == 1 and "Рулонний матеріал з керамічного волокна" in recheck[0]
    assert "LOOK AGAIN" in recheck[0]  # перепитування, не відмова
    assert "з'єдн" not in yaml.safe_load((tmp_path / "exclude_patterns.yml").read_text("utf-8"))
    assert llm.usage.calls == 4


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
    # повторна перевірка null не з'їдає єдину спробу (retries=0): два питання про один рядок
    assert seen == ["миска металева", "миска металева"]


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
    assert patterns.data["тип"]["сухий"] == ["печиво"]


def test_parse_pattern_that_clashes_with_settled_value_is_sent_back(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["паштет яловичий", "печиво сухе"]})
    spec = MarketConfig.model_validate(
        {
            "name": "A",
            "description": "паштет це вологий, печиво це сухий",
            "fields": {"тип": ["вологий", "сухий"]},
        }
    )
    answers = iter(
        [
            {"pattern": "паштет", "value": "вологий"},
            {"pattern": "яловичий|печиво", "value": "сухий"},
            {"pattern": "печиво", "value": "сухий"},
        ]
    )
    llm = FakeLLM(lambda row, prompt: next(answers))
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions())
    assert result.frame["тип"].to_list() == ["вологий", "сухий"]
    assert llm.usage.calls == 3
    assert "іншим значенням" in llm.prompts[2]
    assert "паштет яловичий" in llm.prompts[2]
    assert patterns.data["тип"]["сухий"] == ["печиво"]


def test_general_that_does_not_uniquely_settle_is_not_kept(tmp_path: Path) -> None:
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
    llm = FakeLLM(lambda row, prompt: {"pattern": "печиво паштет", "value": "вологий"})
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions())
    assert result.frame["тип"].to_list() == ["вологий", "сухий"]
    assert patterns.data["тип"]["вологий"] == ["паштет", "^печиво паштет$"]
    assert patterns.data["тип"]["сухий"] == ["печиво"]


def _declaration(brand: str) -> str:
    return (
        f"Плити мінераловатні {brand} густина 35 хімічний склад оксид кремнію не більше "
        "п'ятдесяти шести відсотків оксид калію не більше двох виробник завод "
        "теплоізоляційних матеріалів країна виробництва UA"
    )


def test_row_copy_is_rewritten_to_value_anchor(tmp_path: Path) -> None:
    light, cottage = _declaration("ULTRAWOOL LIGHT"), _declaration("ULTRAWOOL COTTAGE")
    assert len(light) > 80
    frame = pl.DataFrame({COLUMN: [light, cottage]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"Brand": "торговельна марка"}}
    )
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    llm = FakeLLM(lambda row, prompt: {"pattern": row, "value": "ULTRAWOOL"})
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions())
    assert result.frame["Brand"].to_list() == ["ULTRAWOOL", "ULTRAWOOL"]
    assert llm.usage.calls == 1
    assert patterns.data["Brand"]["ULTRAWOOL"] == [r"\bULTRAWOOL\b"]


def test_bad_pattern_falls_back_to_value_anchor_not_row_copy(tmp_path: Path) -> None:
    text = _declaration("ULTRAWOOL LIGHT")
    frame = pl.DataFrame({COLUMN: [text]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"Brand": "торговельна марка"}}
    )
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    llm = FakeLLM(lambda row, prompt: {"pattern": "(", "value": "ULTRAWOOL"})
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions(retries=0))
    assert result.frame["Brand"].to_list() == ["ULTRAWOOL"]
    assert patterns.data["Brand"]["ULTRAWOOL"] == [r"\bULTRAWOOL\b"]


def test_row_copy_without_value_in_text_is_not_stored(tmp_path: Path) -> None:
    text = _declaration("набір для тварин")
    frame = pl.DataFrame({COLUMN: [text]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "паштет це вологий", "fields": {"тип": ["вологий", "сухий"]}}
    )
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    llm = FakeLLM(lambda row, prompt: {"pattern": row, "value": "вологий"})
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions(retries=0))
    assert result.frame["тип"].to_list() == [None]
    assert result.stats[0].undecided == 1
    assert "тип" not in patterns.data


def test_long_conflicting_row_is_stored_as_hash_not_as_declaration_copy(tmp_path: Path) -> None:
    filler = "хімічний склад оксид кремнію не більше п'ятдесяти шести відсотків "
    row = f"печиво паштет {filler * 2}виробник завод теплоізоляція"
    assert len(row) > 80
    frame = pl.DataFrame({COLUMN: [row]})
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
    llm = FakeLLM(lambda row, prompt: {"pattern": "паштет", "value": "вологий"})
    marks = RowMarks(tmp_path / "rows.yml")
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions(), marks=marks)
    # «паштет» і «печиво» обидва збігаються → точне рішення для цього рядка, хешем у rows.yml
    assert result.frame["тип"].to_list() == ["вологий"]
    assert result.stats[0].undecided == 0
    assert marks.field_marks("тип") == {"вологий": {row_key(row)}}
    assert patterns.data["тип"]["вологий"] == ["паштет"]
    assert patterns.data["тип"]["сухий"] == ["печиво"]
    stored = [p for rules in patterns.data["тип"].values() for p in rules]
    assert all(not is_bulky_pattern(p) for p in stored)


def test_closed_null_is_retried_then_stored_as_exact_empty(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Пакет білий"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "печиво це сухий корм", "fields": {"тип": ["вологий", "сухий"]}}
    )
    llm = FakeLLM(lambda row, prompt: {"pattern": "пакет", "value": None})
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    marks = RowMarks(None)
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions(retries=2), marks=marks)
    assert llm.usage.calls == 2
    assert "знову поверни null" in llm.prompts[-1]
    assert result.frame["тип"].to_list() == [None]
    assert marks.field_keys("тип") == {row_key("Пакет білий")}
    assert "тип" not in patterns.data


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
    # Конфіг — бриф аналітика: де мовчить, модель вирішує зі свого знання ринку, але не вгадує.
    assert "analyst's brief" in system and "own knowledge of the market" in system
    assert "ITEM ITSELF" in system
    assert "Do not guess" in system
    assert "they themselves name" not in system
    assert "dose" not in system
    assert "logo" not in system


def test_closed_field_hint_stays_in_its_own_prompt() -> None:
    config = MarketConfig.model_validate(
        {
            "name": "Корми",
            "description": "Корм для тварин.",
            "fields": {
                "тип": {"values": ["вологий", "сухий"], "hint": "печиво і snack — сухий"},
                "марка": "торговельна марка",
            },
        }
    )
    kind, brand = config.field_specs()
    assert kind.is_closed and kind.values == ("вологий", "сухий")
    assert "MEANING: печиво і snack — сухий" in extract_system(config, kind)
    assert "печиво" not in extract_system(config, brand)


def test_closed_values_removed_from_config_are_dropped_and_reasked(tmp_path: Path) -> None:
    config = MarketConfig.model_validate(
        {"name": "A", "description": "ТЕХНО: THERMOWOOL", "fields": {"Brand": ["ТЕХНО"]}}
    )
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    patterns.add("Brand", "THERMOWOOL", r"\bTHERMOWOOL")
    frame = pl.DataFrame({COLUMN: ["Плити THERMOWOOL"]})
    llm = FakeLLM(lambda row, prompt: {"pattern": r"\bTHERMOWOOL", "value": "ТЕХНО"})
    result = parse_fields(frame, COLUMN, config, llm, patterns, LoopOptions())
    assert result.frame["Brand"].to_list() == ["ТЕХНО"]
    assert result.stats[0].dropped == ("THERMOWOOL",)
    assert set(ValuePatterns(tmp_path / "patterns.yml").load().data["Brand"]) == {"ТЕХНО"}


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
        def generate(self, *, system: str, prompt: str, schema: type, **kwargs) -> str:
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
    result = parse_fields(
        frame,
        COLUMN,
        spec,
        llm,
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(),
    )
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


def test_brand_matched_by_another_field_is_not_evidence(tmp_path: Path) -> None:
    """Бренд — не ознака типу: його вже ловить збережений патерн іншого поля (рушій ринку не знає)."""
    frame = pl.DataFrame({COLUMN: ["Ловіт Блю С, 375г", "Ловіт Блю С великий"]})
    spec = MarketConfig.model_validate(
        {"name": "Корми", "description": "Корми.", "fields": {"TM": "марка", "тип": ["вологий", "сухий"]}}
    )
    patterns = ValuePatterns(tmp_path / "p.yml")
    patterns.add("TM", "Ловіт", r"\bловіт\w*")

    def respond(row: str, prompt: str) -> dict:
        if "TARGET CHARACTERISTIC: TM" in prompt or "іншої характеристики" in prompt:
            return {"pattern": "x", "value": None}
        if "знову поверни null" in prompt:
            return {"pattern": "x", "value": None}
        return {"pattern": "ловіт", "value": "вологий"}

    llm = FakeLLM(respond)
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions(), only=["тип"])
    assert result.frame["тип"].to_list() == [None, None]
    assert any("іншої характеристики (TM: «Ловіт»)" in p for p in llm.prompts)
    assert "вологий" not in patterns.data.get("тип", {})


def test_closed_field_listed_first_still_sees_brand_found_in_same_run(tmp_path: Path) -> None:
    """Порядок полів у конфігу не важить: вільні поля розбираються раніше за закриті."""
    frame = pl.DataFrame({COLUMN: ["Ловіт Блю С, 375г", "Ловіт Блю С великий"]})
    spec = MarketConfig.model_validate(
        {"name": "Корми", "description": "Корми.", "fields": {"тип": ["вологий", "сухий"], "TM": "марка"}}
    )
    llm_system: list[str] = []

    class Track(FakeLLM):
        def generate(self, *, system: str, prompt: str, schema: type, **kwargs) -> str:
            llm_system.append(system)
            return super().generate(system=system, prompt=prompt, schema=schema)

    def respond(row: str, prompt: str) -> dict:
        if "TARGET CHARACTERISTIC: TM" in llm_system[-1]:
            return {"pattern": r"\bловіт\w*", "value": "Ловіт"}
        if "іншої характеристики" in prompt or "знову поверни null" in prompt:
            return {"pattern": "x", "value": None}
        return {"pattern": "ловіт", "value": "вологий"}

    result = parse_fields(
        frame, COLUMN, spec, Track(respond), ValuePatterns(tmp_path / "p.yml"), LoopOptions()
    )
    assert result.frame.columns[-2:] == ["тип", "TM"]  # колонки — в порядку конфігу
    assert result.frame["TM"].to_list() == ["Ловіт", "Ловіт"]
    assert result.frame["тип"].to_list() == [None, None]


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


def test_closed_value_on_cue_the_config_does_not_name_is_accepted(tmp_path: Path) -> None:
    """Конфіг — бриф, а не межа: ознаку товару, якої в описі немає, модель визначає сама."""
    frame = pl.DataFrame({COLUMN: ["Корм гранули Alpha 3 кг", "Корм гранули Beta"]})
    spec = MarketConfig.model_validate(
        {"name": "Корми", "description": "Корми для тварин.", "fields": {"тип": ["вологий", "сухий"]}}
    )
    llm = FakeLLM(lambda row, prompt: {"pattern": r"\bгранул\w*", "value": "сухий"})
    result = parse_fields(frame, COLUMN, spec, llm, ValuePatterns(tmp_path / "p.yml"), LoopOptions())
    assert result.frame["тип"].to_list() == ["сухий", "сухий"]
    assert llm.usage.calls == 1


def test_number_or_quantity_is_not_evidence_for_closed_value(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Корм Alpha 500 г"]})
    spec = MarketConfig.model_validate(
        {"name": "Корми", "description": "Корми для тварин.", "fields": {"тип": ["вологий", "сухий"]}}
    )

    def respond(row: str, prompt: str) -> dict:
        if "число, кількість чи розмір" in prompt or "знову поверни null" in prompt:
            return {"pattern": "x", "value": None}
        return {"pattern": r"500\s*г", "value": "сухий"}

    llm = FakeLLM(respond)
    patterns = ValuePatterns(tmp_path / "p.yml")
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions())
    assert result.frame["тип"].to_list() == [None]
    assert "сухий" not in patterns.data.get("тип", {})


def test_closed_field_accepts_inflected_evidence_from_description(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Мінеральна вата у листах", "Теплоізоляційні плити базальтові"]})
    spec = MarketConfig.model_validate(
        {
            "name": "A",
            "description": "форма slab: плита, лист. roll: рулон.",
            "fields": {"форма": ["slab", "roll"]},
        }
    )
    answers = iter(
        [
            {"pattern": r"листах", "value": "slab"},
            {"pattern": r"плити", "value": "slab"},
        ]
    )
    result = parse_fields(
        frame,
        COLUMN,
        spec,
        FakeLLM(lambda row, prompt: next(answers)),
        ValuePatterns(tmp_path / "p.yml"),
        LoopOptions(retries=0),
    )
    assert result.frame["форма"].to_list() == ["slab", "slab"]
    assert result.stats[0].undecided == 0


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


def test_stabilize_groups_shipment_ids_but_keeps_measures() -> None:
    texts = pl.Series(
        [
            "THERMOWOOL 1200.600.100 КІЛЬКІСТЬ - 76.032 М3 - 1056 ШТ НОМЕР ПАРТІЇ: 3831 ТМ ТЕХНО",
            "THERMOWOOL 1200.600.100 КІЛЬКІСТЬ - 76.032 М3 - 1248 ШТ НОМЕР ПАРТІЇ: 3908 ТМ ТЕХНО",
            "THERMOWOOL 1200.600.50 КІЛЬКІСТЬ - 76.032 М3 - 2112 ШТ НОМЕР ПАРТІЇ: 3577 ТМ ТЕХНО",
            "THERMOWOOL 1200.600.100 КІЛЬКІСТЬ - 89.856 М3 - 1056 ШТ НОМЕР ПАРТІЇ: 3831 ТМ ТЕХНО",
        ]
    )
    keys = stabilize(texts)
    assert keys[0] == keys[1]  # лічильні одиниці й номер партії — поставка, не товар
    assert keys[0] != keys[2]
    # Одиниці міри рушій не вважає поставкою: для іншого ринку м³ чи м² — характеристика товару.
    assert keys[0] != keys[3] and "76.032 М3" in keys[0]
    assert "1200.600.100" in keys[0]
    assert "3831" not in keys[0]
    assert "1056" not in keys[0]


def test_clip_ends_keeps_head_and_tail() -> None:
    text = "START-" + ("x" * 200) + "-BRAND_AT_END"
    shown = clip(text, 80, mode=ClipMode.ENDS)
    assert shown.startswith("START-")
    assert shown.endswith("-BRAND_AT_END")
    assert "…" in shown
    assert clip(text, 80, mode=ClipMode.HEAD).endswith("…")
    assert "BRAND_AT_END" not in clip(text, 80, mode=ClipMode.HEAD)


def test_long_row_prompt_clips_ends_and_shows_one_similar(config, tmp_path: Path) -> None:
    filler = "шар опису " * 400
    long_a = "Плити " + filler + " ТМ ALPHA"
    long_b = "Плити " + filler + " ТМ BETA"
    extra = "Плити " + filler + " ТМ GAMMA"
    frame = pl.DataFrame({COLUMN: [long_a, long_b, extra]})
    llm = FakeLLM(lambda row, prompt: {"include_pattern": r"Плити", "exclude_pattern": None})
    run_filter(
        frame,
        config,
        llm,
        tmp_path,
        options=LoopOptions(prompt_chars=1000, examples=1, clip_mode=ClipMode.ENDS, retries=1),
    )
    prompt = llm.prompts[0]
    row = prompt.split("ROW:\n", 1)[1].split("\n\n", 1)[0]
    assert len(row) <= 1000
    assert row.startswith("Плити")
    assert row.endswith("ALPHA") or row.endswith("BETA") or row.endswith("GAMMA")
    similar = prompt.split("SIMILAR ROWS", 1)[1]
    assert similar.count("\n- ") == 1


def test_stable_catalog_one_llm_call_for_shipment_variants(tmp_path: Path) -> None:
    frame = pl.DataFrame(
        {
            COLUMN: [
                "Плити THERMOWOOL 1200.600.100. 76.032 М3 1056 ШТ. ПАРТІЇ: 3831. ТМ ТЕХНО",
                "Плити THERMOWOOL 1200.600.100. 76.032 М3 1248 ШТ. ПАРТІЇ: 3908. ТМ ТЕХНО",
            ]
        }
    )
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"Brand": "торговельна марка"}}
    )
    llm = FakeLLM(lambda row, prompt: {"pattern": r"\bТЕХНО\b", "value": "ТЕХНО"})
    result = parse_fields(
        frame,
        COLUMN,
        spec,
        llm,
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(catalog_key=CatalogKey.STABLE),
    )
    assert llm.usage.calls == 1
    assert result.frame["Brand"].to_list() == ["ТЕХНО", "ТЕХНО"]
    catalog = build_catalog(frame, COLUMN, catalog_key=CatalogKey.STABLE)
    assert len(catalog.texts) == 1


def test_conflicting_saved_patterns_stay_undecided_without_llm(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Марка ТЕХНО лінійка THERMOWOOL"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"Brand": "торговельна марка"}}
    )
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    patterns.add("Brand", "ТЕХНО", r"\bТЕХНО\b")
    patterns.add("Brand", "THERMOWOOL", r"\bTHERMOWOOL\b")
    llm = FakeLLM(lambda row, prompt: (_ for _ in ()).throw(AssertionError("LLM не потрібна")))
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions(max_calls=0))
    assert result.frame["Brand"].to_list() == [None]
    assert result.stats[0].undecided == 1


def test_parse_runs_fields_one_after_another(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Корм сухий Alpha", "Корм вологий Beta"]})
    spec = MarketConfig.model_validate(
        {
            "name": "A",
            "description": "B",
            "fields": {"бренд": "торгова марка", "тип": ["вологий", "сухий"]},
        }
    )
    seen: list[str] = []

    class Track(FakeLLM):
        def generate(self, *, system: str, prompt: str, schema: type, **kwargs) -> str:
            seen.append("бренд" if "TARGET CHARACTERISTIC: бренд" in system else "тип")
            return super().generate(system=system, prompt=prompt, schema=schema)

    def respond(row: str, prompt: str) -> dict:
        field = seen[-1]
        low = row.lower()
        if field == "бренд":
            brand = "Alpha" if "alpha" in low else "Beta"
            return {"pattern": brand, "value": brand}
        dry = "сух" in low
        return {"pattern": "сух" if dry else "волог", "value": "сухий" if dry else "вологий"}

    result = parse_fields(
        frame, COLUMN, spec, Track(respond), ValuePatterns(tmp_path / "patterns.yml"), LoopOptions()
    )
    assert result.frame["бренд"].to_list() == ["Alpha", "Beta"]
    assert result.frame["тип"].to_list() == ["сухий", "вологий"]
    assert seen[0] == "бренд"
    assert seen.index("тип") > max(i for i, name in enumerate(seen) if name == "бренд")


def test_max_calls_budget_is_per_field(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Набір А", "Набір Б", "Набір В"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"бренд": "торгова марка", "лінія": "лінійка"}}
    )
    llm = FakeLLM(lambda row, prompt: {"pattern": "набір", "value": None})
    result = parse_fields(
        frame,
        COLUMN,
        spec,
        llm,
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(max_calls=2),
    )
    # Порожнє значення не узагальнюється: 2 виклики на поле, не спільні 2 на файл.
    assert llm.usage.calls == 4
    assert result.stats[0].empty == 2
    assert result.stats[1].empty == 2
    assert result.stats[0].undecided == 1
    assert result.stats[1].undecided == 1


def _measure_spec() -> MarketConfig:
    return MarketConfig.model_validate(
        {
            "name": "A",
            "description": "B",
            "fields": {
                "товщина": {
                    "type": "measure",
                    "hint": "одна товщина в міліметрах, наприклад «100 мм»; кілька різних товщин — порожньо",
                }
            },
        }
    )


def test_measure_keeps_short_unit_pattern(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Плити 1200x600x100мм IZOVAT", "Плити 1200x600x100 мм THERMOWOOL"]})
    llm = FakeLLM(lambda row, prompt: {"pattern": r"100\s*мм", "value": "100 мм"})
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    result = parse_fields(frame, COLUMN, _measure_spec(), llm, patterns, LoopOptions())
    assert result.frame["товщина (мм)"].to_list() == [100.0, 100.0]
    assert llm.usage.calls == 1
    assert patterns.data["товщина"]["100 мм"] == [r"100\s*мм"]


def _density_spec() -> MarketConfig:
    return MarketConfig.model_validate(
        {
            "name": "A",
            "description": "B",
            "fields": {"густина": {"type": "measure", "hint": "густина в кг/м³, наприклад «35 кг/м³»"}},
        }
    )


def test_measure_stops_asking_rows_without_unit_after_confirmed_nulls(tmp_path: Path) -> None:
    rows = [f"Плити IZOVAT {n} білі" for n in range(6)] + ["Плити густина 35 кг/м3"]
    frame = pl.DataFrame({COLUMN: rows})

    def answer(row: str, prompt: str) -> dict:
        if "кг/м3" in row:
            return {"pattern": r"35\s*кг/м3", "value": "35 кг/м³"}
        return {"pattern": "x", "value": None}

    llm = FakeLLM(answer)
    result = parse_fields(
        frame, COLUMN, _density_spec(), llm, ValuePatterns(tmp_path / "p.yml"), LoopOptions()
    )
    assert llm.usage.calls == 4  # 3 підтверджені null без одиниці + рядок зі значенням
    assert result.frame["густина (кг/м³)"].to_list() == [None] * 6 + [35.0]
    assert result.stats[0].undecided == 0


def test_measure_keeps_asking_when_value_hides_without_unit(tmp_path: Path) -> None:
    rows = [f"Плити IZOVAT ({n}00.600.100)" for n in range(1, 6)]
    frame = pl.DataFrame({COLUMN: rows})
    llm = FakeLLM(lambda row, prompt: {"pattern": r"\.100\)|100\s*мм", "value": "100 мм"})
    result = parse_fields(
        frame, COLUMN, _measure_spec(), llm, ValuePatterns(tmp_path / "p.yml"), LoopOptions()
    )
    assert result.frame["товщина (мм)"].to_list() == [100.0] * 5


def test_measure_rejects_brand_line_as_density_pattern(tmp_path: Path) -> None:
    spec = MarketConfig.model_validate(
        {
            "name": "A",
            "description": "B",
            "fields": {
                "густина": {
                    "type": "measure",
                    "hint": "одна густина в кг/м³, наприклад «140 кг/м³»; кілька різних густин — порожньо",
                }
            },
        }
    )
    frame = pl.DataFrame({COLUMN: ["Плити Izovat 105 1000х600х50мм густина 135 кг/м3"]})
    llm = FakeLLM(lambda row, prompt: {"pattern": r"\bIzovat 105\b", "value": "105 кг/м³"})
    result = parse_fields(
        frame,
        COLUMN,
        spec,
        llm,
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(retries=0),
    )
    assert result.frame["густина (кг/м³)"].to_list() == [None]
    assert result.stats[0].undecided == 1
    assert "густина" not in ValuePatterns(tmp_path / "patterns.yml").load().data


def test_measure_rejects_full_dimension_triple(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Плити 1200x600x100мм"]})
    llm = FakeLLM(lambda row, prompt: {"pattern": r"\b1200[.*xх]600[.*xх]100\b", "value": "100 мм"})
    result = parse_fields(
        frame,
        COLUMN,
        _measure_spec(),
        llm,
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(retries=0),
    )
    assert result.frame["товщина (мм)"].to_list() == [None]
    assert result.stats[0].undecided == 1


def test_measure_several_numbers_asks_for_null(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["IZOVAT Roof 2400х1200х50мм та 170мм та 20мм"]})
    answers = iter(
        [
            {"pattern": r"50\s*мм", "value": "50 мм"},
            {"pattern": "x", "value": None},
        ]
    )
    llm = FakeLLM(lambda row, prompt: next(answers))
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    marks = RowMarks(None)
    result = parse_fields(frame, COLUMN, _measure_spec(), llm, patterns, LoopOptions(), marks=marks)
    assert result.frame["товщина (мм)"].to_list() == [None]
    assert result.stats[0].empty == 1
    assert "кілька різних чисел" in llm.prompts[1]
    assert marks.field_keys("товщина") == {row_key(frame[COLUMN][0])}


@pytest.mark.parametrize(
    ("text", "pattern", "value"),
    [
        # Розмір у тій самій одиниці — не друга товщина; «3.00» — те саме число, що «3 мм».
        ("ПММА листи PMMA CLEAR SHEET 3.00мм 2050х3050мм-220шт.", r"SHEET\s+(\d+\.\d+)мм", "3 мм"),
        # Поріг митного опису не бере сам pattern.
        (
            "завтовшки більш як 0,35 мм використовуються в промисловості: APET SHEET 0.50мм",
            r"SHEET\s+(\d+\.\d+)мм",
            "0.5 мм",
        ),
        ("PET 000 CLEAR 0,50мм 2050*1250мм -350 листів", r"0,50мм", "0.5 мм"),
    ],
)
def test_measure_ignores_other_numbers_in_the_same_unit(
    tmp_path: Path, text: str, pattern: str, value: str
) -> None:
    frame = pl.DataFrame({COLUMN: [text]})
    llm = FakeLLM(lambda row, prompt: {"pattern": pattern, "value": value})
    events: list[StepEvent] = []
    result = parse_fields(
        frame,
        COLUMN,
        _measure_spec(),
        llm,
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(retries=0),
        on_step=events.append,
    )
    assert result.frame["товщина (мм)"].to_list() == [measure_number(value)]
    # Лог показує значення рядка, а не лише збережений шаблон «{} мм».
    template = "(" in pattern
    assert events[-1].value == (f"{value} (шаблон {{}} мм)" if template else value)


def _parse_one(tmp_path: Path, text: str, pattern: str, value: str) -> list[float | None]:
    llm = FakeLLM(lambda row, prompt: {"pattern": pattern, "value": value})
    result = parse_fields(
        pl.DataFrame({COLUMN: [text]}),
        COLUMN,
        _measure_spec(),
        llm,
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(retries=0),
    )
    return result.frame["товщина (мм)"].to_list()


def test_measure_value_has_one_format() -> None:
    """«3мм», «3,00 MM» і «3 мм» — одне значення: інакше таблиця розходиться, а патерни конфліктують."""
    spec = _measure_spec().field_specs()[0]
    assert measure_format("3мм", spec) == "3 мм"
    assert measure_format("3,00 MM", spec) == "3 мм"  # латинські «MM» — одиниця з hint
    assert measure_format("{}мм", spec) == "{} мм"
    assert measure_format("0.50", spec) == "0.5 мм"  # одиниця одна в hint — дописується


def test_measure_column_carries_the_unit_in_its_name() -> None:
    """У таблиці вимір — число; одиниця в назві: суфікс «товщина (мм)» або сама назва поля («кг»)."""
    thickness = _measure_spec().field_specs()[0]
    assert measure_column(thickness) == "товщина (мм)"
    assert measure_number("3 мм") == 3.0 and measure_number("0.5 мм") == 0.5
    assert measure_number(None) is None and measure_number("багато") is None

    def spec(name: str, hint: str):
        cfg = MarketConfig.model_validate(
            {"name": "A", "description": "B", "fields": {name: {"type": "measure", "hint": hint}}}
        )
        return cfg.field_specs()[0]

    assert measure_column(spec("кг", "вага в кг, наприклад «892.86 кг»")) == "кг"
    assert measure_column(spec("густина", "густина, наприклад «35 кг/м³»")) == "густина (кг/м³)"
    assert measure_column(spec("діаметр", "діаметр числом")) == "діаметр"


def test_measure_rerun_replaces_previous_text_column(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Плити 100 мм"], "товщина": ["100 мм"]})
    llm = FakeLLM(lambda row, prompt: {"pattern": r"100\s*мм", "value": "100 мм"})
    patterns = ValuePatterns(tmp_path / "p.yml")
    first = parse_fields(frame, COLUMN, _measure_spec(), llm, patterns, LoopOptions())
    again = parse_fields(first.frame, COLUMN, _measure_spec(), llm, patterns, LoopOptions())
    assert "товщина" not in again.frame.columns
    assert again.frame["товщина (мм)"].to_list() == [100.0]


def _unit_spec() -> FieldSpec:
    return MarketConfig.model_validate(
        {
            "name": "A",
            "description": "B",
            "fields": {"товщина": {"type": "measure", "hint": "в мм, наприклад «3 мм»"}},
        }
    ).field_specs()[0]


def test_unit_candidates_are_hints_without_sizes_and_codes() -> None:
    from adn.parsing import _unit_candidates

    spec = _unit_spec()
    assert _unit_candidates("PET 0,50мм 2050*1250мм -350 листів", spec) == ["0.5"]
    assert _unit_candidates("Лист 0,50мм, завтовшки понад 0,35мм", spec) == ["0.5", "0.35"]
    assert _unit_candidates("Лист 3 x 2050 x 3050 мм", spec) == []
    assert _unit_candidates("Лист 3мм2 PET", spec) == []


def test_unit_candidates_reach_the_prompt_but_model_decides(tmp_path: Path) -> None:
    prompts: list[str] = []

    def answer(row: str, prompt: str) -> dict[str, object]:
        prompts.append(prompt)
        return {"pattern": "x", "value": None}

    result = parse_fields(
        pl.DataFrame({COLUMN: ["PET 0,50мм 2050*1250мм"]}),
        COLUMN,
        MarketConfig.model_validate(
            {
                "name": "A",
                "description": "B",
                "fields": {"товщина": {"type": "measure", "hint": "в мм, наприклад «3 мм»"}},
            }
        ),
        FakeLLM(answer),
        ValuePatterns(tmp_path / "p.yml"),
        LoopOptions(),
    )
    assert any("NUMBERS FOUND NEXT TO THE UNIT" in p and "0.5" in p for p in prompts)
    assert result.frame["товщина (мм)"].to_list() == [None]  # без відповіді моделі значення немає


def test_measure_accepts_unit_in_latin_script(tmp_path: Path) -> None:
    assert _parse_one(tmp_path, "AKRYLON Clear - 1,5 mm -80шт", r"-\s*(\d+,\d+)\s*mm", "1,5мм") == [1.5]


def test_measure_widens_integer_group_to_decimal(tmp_path: Path) -> None:
    """`(\\d+)\\s*мм` у «1,8 мм» узяв би «8»: група приймає дробове число."""
    assert _parse_one(tmp_path, "Лист PMMA 1,8 мм 2050x3050", r"(\d+)\s*мм", "1.8 мм") == [1.8]


def test_measure_rejects_number_held_by_count_word(tmp_path: Path) -> None:
    """`\\d+` поруч ще не запис розміру: «листів 190» — кількість, а не товщина."""
    text = "оргскло white 432 листів 190 -2813,08кг"
    assert _parse_one(tmp_path, text, r"white\s+\d+\s+листів\s+(\d+)", "190 мм") == [None]


def test_measure_accepts_slash_separated_size_record(tmp_path: Path) -> None:
    """«0,49/522/3» — запис розміру без одиниці; пара через «/» («PET/PE», «1/2») — ні."""
    text = "Laminat PET/PE 0,49/522/3 (bialy kremowy) - 10236кг"
    assert _parse_one(tmp_path, text, r"(\d+,\d+)/\d+/\d+", "0.49 мм") == [0.49]
    assert _parse_one(tmp_path / "pair", text, r"pet/pe\s*(\d+,\d+)", "0.49 мм") == [None]


def test_narrow_digits_keeps_tokens_of_unmatched_branch() -> None:
    """`\\d+` у необов'язковій частині, що не збіглася, лишається; інші групи не зсувають нумерацію."""
    assert narrow_digits(r"(?:\d+\s*x\s*)?(\d+)\s*mm", "3mm") == r"(?:\d+\s*x\s*)?(\d+)\s*mm"
    assert narrow_digits(r"\d+x(\d+)mm(\w)", "1000x3mmq") == r"\d{4}x(\d+)mm(\w)"


def test_measure_values_of_previous_runs_are_reformatted(tmp_path: Path) -> None:
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    patterns.add("товщина", "{}мм", r"(\d+)мм")
    patterns.add("товщина", "{} мм", r"(\d+) мм")
    llm = FakeLLM(lambda row, prompt: {"pattern": "x", "value": None})
    frame = pl.DataFrame({COLUMN: ["Лист 3мм", "Лист 4 мм"]})
    result = parse_fields(frame, COLUMN, _measure_spec(), llm, patterns, LoopOptions())
    assert result.frame["товщина (мм)"].to_list() == [3.0, 4.0]
    assert patterns.data["товщина"] == {"{} мм": [r"(\d+)мм", r"(\d+) мм"]}
    assert llm.usage.calls == 0


def test_measure_does_not_fallback_to_value_anchor(tmp_path: Path) -> None:
    text = (
        "Плити мінераловатні 1200x600x100мм густина 35 хімічний склад оксид кремнію не більше "
        "п'ятдесяти шести відсотків виробник завод теплоізоляційних матеріалів"
    )
    frame = pl.DataFrame({COLUMN: [text]})
    llm = FakeLLM(lambda row, prompt: {"pattern": "(", "value": "100 мм"})
    result = parse_fields(
        frame,
        COLUMN,
        _measure_spec(),
        llm,
        ValuePatterns(tmp_path / "patterns.yml"),
        LoopOptions(retries=0),
    )
    assert result.frame["товщина (мм)"].to_list() == [None]
    assert result.stats[0].undecided == 1


def test_measure_prompt_asks_for_capture_group_without_brands() -> None:
    system = extract_system(_measure_spec(), _measure_spec().field_specs()[0])
    assert "KIND: measure" in system
    assert "ONE capture group" in system
    assert "product line" in system
    assert "lock that number" not in system  # це правило лише для звичайних полів


def test_measure_capture_template_fills_rows_with_their_own_number(tmp_path: Path) -> None:
    rows = ["Плити 1200x600x100мм A", "Плити 1200x600x50мм B", "Плити 1200x600x050мм C", "Плити без розміру"]
    frame = pl.DataFrame({COLUMN: rows})

    def answer(row: str, prompt: str) -> dict:
        if not row:
            return {"wrong": []}  # перевірка шаблону: усі значення правильні
        if "x" in row:
            return {"pattern": r"\d+x\d+x(\d+)\s*мм", "value": "100 мм"}
        return {"pattern": "x", "value": None}

    llm = FakeLLM(answer)
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    result = parse_fields(frame, COLUMN, _measure_spec(), llm, patterns, LoopOptions())
    assert result.frame["товщина (мм)"].to_list() == [100.0, 50.0, 50.0, None]
    assert patterns.data["товщина"]["{} мм"] == [r"\d+x\d+x(\d+(?:[.,]\d+)?)\s*мм"]
    verify = [p for p in llm.prompts if "ROW:" not in p]
    assert len(verify) == 1 and "[[1200x600x50мм]] B → 50 мм" in verify[0]


def test_measure_template_narrowed_when_check_finds_wrong_number(tmp_path: Path) -> None:
    rows = ["XPS 1180x580x50-L", "Скловата 050x0610x1250mm"]
    frame = pl.DataFrame({COLUMN: rows})

    def answer(row: str, prompt: str) -> dict:
        if not row:  # перевірка: довжина 1250 в іншому записі розміру — не товщина
            return {"wrong": [i for i, line in enumerate(prompt.splitlines(), 1) if "→ 1250" in line]}
        if "XPS" in row:
            return {"pattern": r"\d+x\d+x(\d+)", "value": "50 мм"}
        return {"pattern": r"(\d+)x\d+x\d+mm", "value": "50 мм"}

    llm = FakeLLM(answer)
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    result = parse_fields(frame, COLUMN, _measure_spec(), llm, patterns, LoopOptions(retries=0))
    assert result.frame["товщина (мм)"].to_list() == [50.0, 50.0]
    # Широкий шаблон не збережено: його звужено до кількості цифр у ROW.
    assert patterns.data["товщина"]["{} мм"] == [
        r"\d{4}x\d{3}x(\d+(?:[.,]\d+)?)",
        r"(\d+(?:[.,]\d+)?)x\d+x\d+mm",
    ]


def test_pattern_with_latin_twin_of_cyrillic_letter_is_folded(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Плити XPS 21х500х3000мм"]})  # кирилична «х»
    llm = FakeLLM(
        lambda row, prompt: {"wrong": []} if not row else {"pattern": r"XPS (\d+)x\d+x\d+", "value": "21 мм"}
    )
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    result = parse_fields(frame, COLUMN, _measure_spec(), llm, patterns, LoopOptions(retries=0))
    assert result.frame["товщина (мм)"].to_list() == [21.0]
    assert patterns.data["товщина"]["{} мм"] == [r"[Xх]PS (\d+(?:[.,]\d+)?)[xх]\d+[xх]\d+"]


def test_measure_accepts_label_synonym_when_unit_follows_number(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Мат щільність 96 кг/м3, 7320х610х25мм"]})
    llm = FakeLLM(lambda row, prompt: {"pattern": r"щільність\s*(\d+)\s*кг/м3", "value": "96 кг/м³"})
    result = parse_fields(
        frame, COLUMN, _density_spec(), llm, ValuePatterns(tmp_path / "p.yml"), LoopOptions(retries=0)
    )
    assert result.frame["густина (кг/м³)"].to_list() == [96.0]


def test_measure_capture_needs_context_beyond_bare_number(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Плити EXTRA 30 (1200.600.200)"]})
    llm = FakeLLM(lambda row, prompt: {"pattern": r"EXTRA (\d+)", "value": "30 мм"})
    result = parse_fields(
        frame, COLUMN, _measure_spec(), llm, ValuePatterns(tmp_path / "p.yml"), LoopOptions(retries=0)
    )
    assert result.frame["товщина (мм)"].to_list() == [None]
    assert result.stats[0].undecided == 1


def test_stabilize_keeps_words_that_only_start_like_ids() -> None:
    texts = pl.Series(
        [
            "Труба туба тумба",
            "Mineral wool tube lotus turn",
            "Izovat 90 Плита 1200x600",
            "НОМЕР ПАРТІЇ: 3808.ФІЗИКО-МЕХАНІЧНІ ПОКАЗНИКИ",
            "ТУ У В.2.7-26.8-35492904-006:2024. ХІМІЧНИЙ СКЛАД",
            "IZOVAT 50мм - 126,72 м.кв.; артикул без номера",
        ]
    )
    keys = stabilize(texts).to_list()
    assert keys[:3] == ["Труба туба тумба", "Mineral wool tube lotus turn", "Izovat 90 Плита 1200x600"]
    assert "3808" not in keys[3] and "ФІЗИКО-МЕХАНІЧНІ" in keys[3]
    assert "35492904" not in keys[4] and "ХІМІЧНИЙ" in keys[4]
    assert "126,72 м.кв" in keys[5] and "50мм" in keys[5] and "артикул без номера" in keys[5]


def test_filter_rejects_row_copy_and_stores_long_exact_decision_as_hash(config, tmp_path: Path) -> None:
    long_row = "Плити мінераловатні" + " дуже довгий опис декларації" * 5
    frame = pl.DataFrame({COLUMN: [long_row, long_row + " інший хвіст"]})
    copy = "^" + long_row + "$"
    llm = FakeLLM(lambda row, prompt: {"include_pattern": copy, "exclude_pattern": None})
    marks = RowMarks(tmp_path / "rows.yml")
    include = PatternList(tmp_path / "include_patterns.yml").load()
    exclude = PatternList(tmp_path / "exclude_patterns.yml").load()
    result = filter_rows(frame, COLUMN, config, llm, include, exclude, LoopOptions(retries=0), None, marks)
    assert llm.usage.calls == 2  # retries=0: по одному питанню на рядок
    # без перевірки довжини ^копія$ першого рядка потрапила б у include_patterns.yml
    assert include.items == []
    assert marks.filter_keys("include") == {row_key(long_row), row_key(long_row + " інший хвіст")}
    assert result.frame["include"].to_list() == [True, True]
    assert result.stats.exact_rows == 2

    silent = FakeLLM(lambda row, prompt: (_ for _ in ()).throw(AssertionError("LLM не потрібна")))
    reloaded = RowMarks(tmp_path / "rows.yml").load()
    again = filter_rows(frame, COLUMN, config, silent, include, exclude, LoopOptions(), None, reloaded)
    assert again.frame["include"].to_list() == [True, True]


def test_field_named_like_description_column_is_an_error(tmp_path: Path) -> None:
    import pytest

    frame = pl.DataFrame({COLUMN: ["a"]})
    spec = MarketConfig.model_validate({"name": "A", "description": "B", "fields": {COLUMN: "опис"}})
    with pytest.raises(ValueError, match="колонкою опису"):
        parse_fields(frame, COLUMN, spec, FakeLLM(dict), ValuePatterns(tmp_path / "p.yml"), LoopOptions())


def test_closed_null_recheck_leaves_the_retry_for_a_bad_pattern(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Плита скловата"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "скловата — GW", "fields": {"тип": ["SW", "GW"]}}
    )
    replies = iter(
        [
            {"pattern": "плита", "value": None},  # перший null → перевірка (без витрати retries)
            {"pattern": "(", "value": "GW"},  # зламаний патерн → використовує єдиний retry
            {"pattern": r"\bскловат\w*", "value": "GW"},
        ]
    )
    llm = FakeLLM(lambda row, prompt: next(replies))
    result = parse_fields(frame, COLUMN, spec, llm, ValuePatterns(tmp_path / "p.yml"), LoopOptions(retries=1))
    assert llm.usage.calls == 3
    assert result.frame["тип"].to_list() == ["GW"]


def test_stale_exact_matches_are_counted(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: ["Snack dog"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "dog — собака", "fields": {"призначення": ["кіт", "собака"]}}
    )
    patterns = ValuePatterns(tmp_path / "p.yml")
    patterns.add("призначення", "собака", r"\bdog\b")
    patterns.add("призначення", "собака", "^Старий рядок$")
    marks = RowMarks(None)
    marks.add_field("призначення", "Рядок, якого вже немає")
    llm = FakeLLM(lambda row, prompt: (_ for _ in ()).throw(AssertionError("LLM не потрібна")))
    result = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions(), marks=marks)
    assert result.stats[0].stale == 2


def test_long_pdv_row_exact_decision_replays_without_llm(tmp_path: Path) -> None:
    # PDV: опис довший за 80 символів, загальний патерн неоднозначний → точне рішення хешем
    row = "Z-профіль оцинкований підсилений " + "для монтажу каркасу покрівлі та стін " * 2
    assert len(row) > 80
    frame = pl.DataFrame({COLUMN: [row, "U-профіль"]})
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "Z — Z-профіль, U — U-профіль", "fields": {"тип": ["Z", "U"]}}
    )
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    # два старі патерни з різними значеннями збігаються з довгим рядком → він неоднозначний
    patterns.add("тип", "U", r"профіль")
    patterns.add("тип", "Z", r"оцинков\w*")
    llm = FakeLLM(lambda r, prompt: {"pattern": r"\bZ-профіл\w*", "value": "Z"})
    marks = RowMarks(tmp_path / "rows.yml")
    first = parse_fields(frame, COLUMN, spec, llm, patterns, LoopOptions(), marks=marks)
    assert first.frame["тип"].to_list() == ["Z", "U"]
    assert llm.usage.calls == 1
    assert marks.field_marks("тип") == {"Z": {row_key(row.strip())}}  # ключ — нормалізований опис

    silent = FakeLLM(lambda r, prompt: (_ for _ in ()).throw(AssertionError("LLM не потрібна")))
    again = parse_fields(
        frame, COLUMN, spec, silent, patterns, LoopOptions(), marks=RowMarks(tmp_path / "rows.yml").load()
    )
    assert again.frame["тип"].to_list() == ["Z", "U"]
    assert all(not is_bulky_pattern(p) for rules in patterns.data["тип"].values() for p in rules)


def test_unit_seed_reads_dot_grouped_number() -> None:
    from adn.parsing import _unit_anchored, _unit_numbers

    anchored = _unit_anchored("м²")
    text = "POLICAM 2.00мм арт. 9001 -1.500,6000м2 Торговельна марка"
    assert _unit_numbers(text, anchored) == ["1500.6"]
    assert _unit_numbers("PALIGHT 3мм - 1 875,75 кв.м", _unit_anchored("кв.м")) == ["1875.75"]


def test_normalize_drops_dot_thousands_before_decimal_comma() -> None:
    from adn.engine import normalize

    texts = pl.Series(["арт. 9 -1.500,6000м2", "1.234.567,8 м2", "версія 2.5 і 3.001 шт", "0.35 мм"])
    assert normalize(texts).to_list() == [
        "арт. 9 -1500,6000м2",
        "1234567,8 м2",
        "версія 2.5 і 3.001 шт",
        "0.35 мм",
    ]


def test_replay_secondary_fills_only_rows_without_other_match(tmp_path: Path) -> None:
    from adn.parsing import replay

    frame = pl.DataFrame({COLUMN: ["Лист AKRYLON, виробник Polycasa", "Лист, марка Polycasa", "Лист"]})
    catalog = build_catalog(frame, COLUMN)
    ledger = replay(catalog, [(r"\bAKRYLON\b", "AKRYLON")], secondary=[(r"\bPolycasa\b", "Polycasa")])
    assert ledger.values.to_list() == ["AKRYLON", "Polycasa", None]


def test_clash_with_decided_rows_becomes_secondary_pattern(tmp_path: Path) -> None:
    """Модель наполягає на «Polycasa», а слово є й у рядку AKRYLON: шаблон стає запасним."""
    rows = ["Лист AKRYLON 3мм, виробник Polycasa", "Лист 5мм марка: Polycasa", "Лист 8мм марка: Polycasa"]
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"Brand": "торговельна марка"}}
    )
    patterns = ValuePatterns(tmp_path / "patterns.yml")
    patterns.add("Brand", "AKRYLON", r"\bAKRYLON\b")
    llm = FakeLLM(lambda row, prompt: {"pattern": r"\bPolycasa\b", "value": "Polycasa"})
    events: list[StepEvent] = []
    result = parse_fields(
        pl.DataFrame({COLUMN: rows}), COLUMN, spec, llm, patterns, LoopOptions(), events.append
    )
    assert result.frame["Brand"].to_list() == ["AKRYLON", "Polycasa", "Polycasa"]
    assert [e.kind for e in events] == ["secondary"]
    assert llm.usage.calls == LoopOptions().retries + 1  # один рядок, решту закрив запасний шаблон
    saved = ValuePatterns(tmp_path / "secondary_patterns.yml").load()
    assert saved.rules("Brand") == [(r"\bPolycasa\b", "Polycasa")]


def test_unresolved_answer_goes_to_review_and_approve_applies(tmp_path: Path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from adn import cli
    from adn.rules import PendingStore

    monkeypatch.chdir(tmp_path)
    target = tmp_path / "data/output/proj"
    spec = MarketConfig.model_validate(
        {"name": "A", "description": "B", "fields": {"тип": ["вологий", "сухий"]}}
    )
    frame = pl.DataFrame({COLUMN: ["Корм 1 кг"]})
    llm = FakeLLM(lambda row, prompt: {"pattern": "гранули", "value": "сухий"})  # шаблону немає в рядку
    patterns = ValuePatterns(target / "patterns.yml")
    marks = RowMarks(target / "rows.yml")
    pending = PendingStore(target / "pending.yml")
    events: list[StepEvent] = []
    result = parse_fields(
        frame, COLUMN, spec, llm, patterns, LoopOptions(), events.append, marks=marks, pending=pending
    )
    assert result.frame["тип"].to_list() == [None]
    assert events[-1].kind == "unresolved" and "pending.yml" in events[-1].note
    assert [entry["value"] for _f, _k, entry in PendingStore(pending.path).load().items()] == ["сухий"]

    outcome = CliRunner().invoke(cli.app, ["customs", "review", "proj", "--approve-all"])
    assert outcome.exit_code == 0, outcome.output
    assert len(PendingStore(pending.path).load()) == 0

    again = parse_fields(
        frame,
        COLUMN,
        spec,
        FakeLLM(lambda row, prompt: pytest.fail("LLM не потрібна")),
        ValuePatterns(patterns.path).load(),
        LoopOptions(max_calls=0),
        marks=RowMarks(marks.path).load(),
    )
    assert again.frame["тип"].to_list() == ["сухий"]


def test_review_shows_full_row_with_value_marked() -> None:
    from adn.cli import _marked

    text = "Листи PMMA " + "опис " * 60 + "(0,75mm) white листів 12"
    shown = _marked(text, {"pattern": r"\(([0-9]+[.,][0-9]+)mm\)"}, "0.75 мм")
    assert shown.plain.strip() == text  # без обрізання
    marked = {shown.plain[span.start : span.end] for span in shown.spans}
    assert "(0,75mm)" in marked and "0,75" in marked
