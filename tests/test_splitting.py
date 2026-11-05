from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest
from conftest import FakeLLM
from openpyxl import Workbook
from typer.testing import CliRunner

from adn import cli
from adn.config import MarketConfig
from adn.engine import LoopOptions
from adn.schemas import ResponseError, SplitAnswer, SplitItem
from adn.splitting import SplitCache, cut, is_candidate, pieces, shares, split_rows
from adn.tables import read_table, write_table

COLUMN = "CCD_SD_TXT"

IZOVAT = (
    '1.Плити теплоізоляційні з мінеральної вати торгової марки "IZOVAT":'
    "IZOVAT Roof R30, 2400х1200х50мм - 28,8 м.кв.;IZOVAT Roof R30, 1200х1200х50мм - 316,8 м.кв.;"
    'IZOVAT Roof R30, 2400х1200х170мм - 43,2 м.кв.;Країна виробництва UA; Виробник: ТОВ "ОБІО"'
)
IZOVAT_ANSWER = {
    "items": [
        {
            "start": "IZOVAT Roof R30, 2400х1200х50мм",
            "target": True,
            "quantity": 28.8,
            "unit": "m2",
        },
        {
            "start": "IZOVAT Roof R30, 1200х1200х50мм",
            "target": True,
            "quantity": 316.8,
            "unit": "m2",
        },
        {
            "start": "IZOVAT Roof R30, 2400х1200х170мм",
            "target": True,
            "quantity": 43.2,
            "unit": "m2",
        },
    ],
    "footer_start": "Країна виробництва",
}
MIXED = (
    "1.Плити THERMOWOOL 45 (1200.600.100ММ).КІЛЬКІСТЬ - 30 М3 - 288 ПЛИТ;"
    "2.Труба сталева 57х3 - 10 М3 - 5 ШТ; ВИРОБНИК: ТЕХНО"
)
MIXED_ANSWER = {
    "items": [
        {"start": "1.Плити THERMOWOOL 45", "target": True, "quantity": 30, "unit": "m3"},
        {"start": "2.Труба сталева 57х3", "target": False, "quantity": 10, "unit": "m3"},
    ],
    "footer_start": "ВИРОБНИК",
}
PIPES = "1.Труба сталева 57х3 - 10 М3 - 5 ШТ;2.Труба сталева 76х3 - 12 М3 - 6 ШТ"
PIPES_ANSWER = {
    "items": [
        {"start": "1.Труба сталева 57х3", "target": False},
        {"start": "2.Труба сталева 76х3", "target": False},
    ]
}
SINGLE = "Плити IZOVAT 90, 1200х600х100мм - 43,2 м.кв."


def market() -> MarketConfig:
    return MarketConfig.model_validate(
        {"name": "Теплоізоляція", "description": "Плити з мінеральної вати.", "fields": {"Brand": "марка"}}
    )


def answers(row: str, prompt: str) -> dict:
    return {IZOVAT: IZOVAT_ANSWER, MIXED: MIXED_ANSWER, PIPES: PIPES_ANSWER}[row]


def declarations() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "id": [1, 2, 3, 4, 5, 6],
            COLUMN: [IZOVAT, SINGLE, MIXED, PIPES, "Серветки 10 шт 20 шт", IZOVAT],
            "GRN": [1000.0, 50.0, 400.0, 70.0, 5.0, 2000.0],
            "KOL1": [100.0, 5.0, 40.0, 7.0, 1.0, 200.0],
            "include": [True, True, True, True, False, True],
        }
    )


def run(frame, llm, tmp_path, **options):
    cache = SplitCache(tmp_path / "splits.yml").load()
    return split_rows(frame, COLUMN, market(), llm, cache, LoopOptions(**options), ("GRN", "KOL1", "KOL2"))


def test_cut_finds_repeated_names_in_order_with_shared_header_and_footer() -> None:
    header, spans, footer = cut(IZOVAT, SplitAnswer.model_validate(IZOVAT_ANSWER))
    assert header.endswith('"IZOVAT":')
    assert spans == [
        "IZOVAT Roof R30, 2400х1200х50мм - 28,8 м.кв",
        "IZOVAT Roof R30, 1200х1200х50мм - 316,8 м.кв",
        "IZOVAT Roof R30, 2400х1200х170мм - 43,2 м.кв",
    ]
    assert footer == 'Країна виробництва UA; Виробник: ТОВ "ОБІО"'
    first = pieces(IZOVAT, SplitAnswer.model_validate(IZOVAT_ANSWER))[0].text
    assert first.startswith("1.Плити теплоізоляційні") and "2400х1200х50мм - 28,8" in first
    assert "316,8" not in first and first.endswith('ТОВ "ОБІО"')


def test_cut_rejects_markers_that_are_missing_out_of_order_or_short() -> None:
    swapped = {"items": list(reversed(IZOVAT_ANSWER["items"]))}
    with pytest.raises(ResponseError, match="не знайдено"):
        cut(IZOVAT, SplitAnswer.model_validate(swapped))
    with pytest.raises(ResponseError, match="закороткий"):
        cut(IZOVAT, SplitAnswer.model_validate({"items": [{"start": "IZO", "target": True}]}))
    wrong_qty = {"items": [{**IZOVAT_ANSWER["items"][0], "quantity": 316.8}, IZOVAT_ANSWER["items"][1]]}
    with pytest.raises(ResponseError, match=r"quantity 316\.8 немає"):
        cut(IZOVAT, SplitAnswer.model_validate(wrong_qty))


def test_cut_accepts_quantity_with_spaced_thousands() -> None:
    text = "Листи ПВХ: PALIGHT 3,00мм (300 листів)- 1 875,75 кв.м; PALIGHT 4,00мм (110 листів)- 687,78 кв.м"
    answer = SplitAnswer.model_validate(
        {
            "items": [
                {"start": "PALIGHT 3,00мм", "target": True, "quantity": 1875.75, "unit": "m2"},
                {"start": "PALIGHT 4,00мм", "target": True, "quantity": 687.78, "unit": "m2"},
            ]
        }
    )
    assert len(cut(text, answer)[1]) == 2
    answer.items[0].quantity = 300
    assert len(cut(text, answer)[1]) == 2
    answer.items[0].quantity = 875.5
    with pytest.raises(ResponseError, match=r"quantity 875\.5"):
        cut(text, answer)


def test_cut_accepts_quantity_with_dotted_thousands() -> None:
    text = "Листи: POLICAM 2.00мм арт. 9001 -1.500,6000м2. POLICAM 3.00мм арт. 9002 -312,6250м2."
    answer = SplitAnswer.model_validate(
        {
            "items": [
                {"start": "POLICAM 2.00мм", "target": True, "quantity": 1500.6, "unit": "m2"},
                {"start": "POLICAM 3.00мм", "target": True, "quantity": 312.625, "unit": "m2"},
            ]
        }
    )
    assert len(cut(text, answer)[1]) == 2


def test_shares_by_shared_unit_else_equal() -> None:
    """Рушій не тлумачить одиниць (ні об'єму, ні площі × товщини): лише спільна одиниця рядка."""

    def item(**kw) -> SplitItem:
        return SplitItem(start="xxxxxxxx", target=True, **kw)

    by_kg = shares([item(quantity=1, unit="kg"), item(quantity=3, unit="KG")])
    assert by_kg == pytest.approx([0.25, 0.75])
    by_m3 = shares([item(quantity=10, unit="m³"), item(quantity=30, unit="m3")])
    assert by_m3 == pytest.approx([0.25, 0.75])
    assert shares([item(quantity=1, unit="m2"), item(quantity=3, unit="m3")]) == [0.5, 0.5]
    assert shares([item(), item(), item(), item()]) == [0.25] * 4


def test_split_rows_creates_item_records_and_allocates_amounts(tmp_path: Path) -> None:
    llm = FakeLLM(answers)
    result = run(declarations(), llm, tmp_path)
    out = result.frame
    assert llm.usage.calls == 3  # IZOVAT (двічі у файлі) + MIXED + PIPES; SINGLE без LLM
    assert out["source_row"].to_list() == [1, 1, 1, 2, 3, 4, 5, 6, 6, 6]
    assert out["split_status"].to_list()[:5] == ["split", "split", "split", "single", "split"]

    areas = [28.8, 316.8, 43.2]
    izovat = out.filter(pl.col("source_row") == 1)
    assert izovat["item_share"].to_list() == pytest.approx([v / sum(areas) for v in areas])
    assert izovat["GRN"].sum() == pytest.approx(1000.0)
    assert izovat["item_quantity"].to_list() == pytest.approx(areas)  # кількість і одиниця — з опису
    assert izovat["item_unit"].n_unique() == 1 and izovat["item_unit"][0] is not None
    assert izovat["item_no"].to_list() == [1, 2, 3] and izovat["item_count"].to_list() == [3, 3, 3]

    mixed = out.filter(pl.col("source_row") == 3)
    assert mixed.height == 1  # труба — не запис, і її частку не переносимо
    assert mixed["GRN"].to_list() == pytest.approx([300.0])
    assert "Труба" not in mixed["item_text"][0] and mixed["item_text"][0].endswith("ВИРОБНИК: ТЕХНО")

    pipes = out.filter(pl.col("source_row") == 4)
    assert pipes["split_status"].to_list() == ["no_target"]
    assert pipes["include"].to_list() == [False]

    outside = out.filter(pl.col("source_row") == 5)
    assert outside["split_status"].to_list() == [None]
    assert outside["GRN"].to_list() == [5.0]  # поза областю filter — рядок без змін

    stats = result.stats
    assert (stats.split, stats.single, stats.no_target, stats.failed) == (3, 1, 1, 0)
    assert stats.items == 3 + 1 + 1 + 3
    assert stats.amount_before == pytest.approx(1000 + 50 + 400 + 70 + 2000)
    assert stats.amount_after == pytest.approx(1000 + 50 + 300 + 2000)


def test_rejected_answer_is_sent_back_and_cache_replays_without_llm(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: [IZOVAT], "include": [True]})
    replies = iter([{"items": [{"start": "IZOVAT Roof R99, 1x1", "target": True}]}, IZOVAT_ANSWER])
    llm = FakeLLM(lambda row, prompt: next(replies))
    first = run(frame, llm, tmp_path)
    assert llm.usage.calls == 2
    assert "не знайдено" in llm.prompts[1]
    assert first.frame.height == 3

    silent = FakeLLM(lambda row, prompt: (_ for _ in ()).throw(AssertionError("LLM не потрібна")))
    again = run(frame, silent, tmp_path)
    assert silent.usage.calls == 0
    assert again.frame.equals(first.frame)


def test_failed_rows_stay_whole_and_are_retried_next_time(tmp_path: Path) -> None:
    frame = pl.DataFrame({COLUMN: [IZOVAT], "GRN": [10.0], "include": [True]})
    broken = FakeLLM(lambda row, prompt: {"items": []})
    result = run(frame, broken, tmp_path, retries=0)
    assert result.frame["split_status"].to_list() == ["failed"]
    assert result.frame["item_text"].to_list() == [IZOVAT]
    assert result.frame["GRN"].to_list() == [10.0]
    assert SplitCache(tmp_path / "splits.yml").load().data == {}

    assert run(frame, FakeLLM(answers), tmp_path).frame.height == 3


def test_max_calls_zero_makes_no_calls(tmp_path: Path) -> None:
    llm = FakeLLM(answers)
    result = run(declarations(), llm, tmp_path, max_calls=0)
    assert llm.usage.calls == 0
    assert result.stats.failed == 4  # кандидати лишились цілими


def test_already_split_file_is_refused(tmp_path: Path) -> None:
    once = run(declarations(), FakeLLM(answers), tmp_path).frame
    with pytest.raises(ValueError, match="уже розбито"):
        run(once, FakeLLM(answers), tmp_path)


def test_candidate_needs_two_quantities() -> None:
    assert is_candidate(IZOVAT)
    assert not is_candidate(SINGLE)
    assert not is_candidate("КІЛЬКІСТЬ - 20.736 М3 - 288 ШТ")  # один товар у двох одиницях
    assert not is_candidate("густина 35 кг/м3, 120 кг/м3; 10 м3")
    assert is_candidate("10 упаковок; 12 упаковок")
    assert is_candidate("ALU M 20x1000 - 150 рулонів. ALU M 30x1000 - 180 рулонів.")
    assert is_candidate("47,52м3Плита 21,12м3")
    assert not is_candidate("IZOVAT 90 плита - 20.736 М3")
    # Одиниці будь-якого ринку, не лише з переліку: рушій їх не тлумачить.
    assert is_candidate("Олія соняшникова 5 л; Олія оливкова 10 л")
    assert is_candidate("Черевики шкіряні 12 пар; Чоботи 8 пар")
    assert not is_candidate("Труба сталева 57х3, 1200х600х50мм - 10 М3")


# ── CLI ──────────────────────────────────────────────────────────────────────

runner = CliRunner()


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    config = tmp_path / "config.yaml"
    config.write_text(
        "name: Теплоізоляція\ndescription: Плити з мінеральної вати.\nfields:\n  Brand: торговельна марка\n",
        encoding="utf-8",
    )
    source = tmp_path / "customs.xlsx"
    write_table(declarations(), source)
    monkeypatch.chdir(tmp_path)
    return {"config": config, "source": source}


def test_cli_split_then_parse_reads_item_text(project: dict[str, Path], monkeypatch) -> None:
    monkeypatch.setattr(cli, "_llm", lambda command: FakeLLM(answers))
    split = ["customs", "split", "demo", "-c", str(project["config"]), "-f", str(project["source"])]
    result = runner.invoke(cli.app, split)
    assert result.exit_code == 0, result.output
    assert "записів-товарів ринку" in result.output
    assert (Path("data/output/demo/splits.yml")).is_file()

    seen: list[str] = []

    def brand(row: str, prompt: str) -> dict:
        seen.append(row)
        if "IZOVAT" in row:
            return {"pattern": r"\bIZOVAT\b", "value": "IZOVAT"}
        return {"pattern": r"\bТЕХНО\b", "value": "ТЕХНО"}

    monkeypatch.setattr(cli, "_llm", lambda command: FakeLLM(brand))
    parse = ["customs", "parse", "demo", "-c", str(project["config"]), "-f", str(project["source"])]
    result = runner.invoke(cli.app, parse)
    assert result.exit_code == 0, result.output
    assert "item_text" in result.output  # parse читає текст товару, не всю декларацію
    assert all("Труба" not in row for row in seen)
    parsed = read_table(project["source"])
    assert parsed.filter(pl.col("source_row") == 3)["Brand"].to_list() == ["ТЕХНО"]

    in_place = runner.invoke(cli.app, split)  # на місці split втратив би аркуш Catalog
    assert in_place.exit_code == 1 and "аркуші" in in_place.output
    again = runner.invoke(cli.app, [*split, "-o", str(project["source"].with_name("again.xlsx"))])
    assert again.exit_code == 1
    assert "уже розбито" in again.output


def test_in_place_write_of_multi_sheet_workbook_is_refused(project: dict[str, Path], monkeypatch) -> None:
    book = Workbook()
    book.active.append([COLUMN, "include"])
    book.active.append([SINGLE, True])
    book.create_sheet("notes").append(["не губити"])
    book.save(project["source"])
    monkeypatch.setattr(cli, "_llm", lambda command: FakeLLM(answers))
    args = ["customs", "split", "demo", "-c", str(project["config"]), "-f", str(project["source"])]
    refused = runner.invoke(cli.app, args)
    assert refused.exit_code == 1
    assert "-o" in refused.output
    out = project["source"].with_name("out.xlsx")
    assert runner.invoke(cli.app, [*args, "-o", str(out)]).exit_code == 0
    assert read_table(out)["split_status"].to_list() == ["single"]


def test_stabilize_keeps_decimal_amount_after_article_dash() -> None:
    from adn.engine import normalize, stabilize

    key = stabilize(normalize(pl.Series(["POLYCRYL 1,5мм арт. 90202792-1500,60м2. Торговельна марка"])))[0]
    assert "1500,60м2" in key and "90202792" not in key
