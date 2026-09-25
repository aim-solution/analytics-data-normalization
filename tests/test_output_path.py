import os

import pytest

from adn import ctx


def test_default_output_is_timestamped_under_project(monkeypatch, tmp_path):
    monkeypatch.setattr(ctx, "ROOT", tmp_path)
    out = ctx.default_output(
        str(tmp_path / "projects" / "triplex-pet-ua"),
        "data/input/Триплекс_1.xlsx",
    )
    assert out.parent == tmp_path / "data" / "output" / "triplex-pet-ua"
    assert out.name.startswith("Триплекс_1__run_")
    assert out.suffix == ".xlsx"


def test_pick_output_refuses_existing_without_yes(monkeypatch, tmp_path):
    monkeypatch.setattr(ctx, "ROOT", tmp_path)
    dest = tmp_path / "normalized_2024-12.xlsx"
    dest.write_bytes(b"old")
    with pytest.raises(SystemExit) as ei:
        ctx.pick_output(
            dest, "projects/thermal-insulation-ua", "in.xlsx", yes=False)
    assert "уже є" in str(ei.value)
    assert dest.read_bytes() == b"old"


def test_pick_output_yes_keeps_explicit_path(tmp_path):
    dest = tmp_path / "normalized_2024-12.xlsx"
    dest.write_bytes(b"old")
    out, diverted = ctx.pick_output(
        dest, "projects/thermal-insulation-ua", "in.xlsx", yes=True)
    assert out == dest
    assert diverted is None


def test_resolve_write_path_diverts_collision(tmp_path):
    dest = tmp_path / "same.xlsx"
    dest.write_bytes(b"old")
    alt = ctx.resolve_write_path(dest, overwrite=False)
    assert alt != dest
    assert alt.name.startswith("same__")
    assert dest.read_bytes() == b"old"


def test_xlsx_list_recurses_newest_first(tmp_path):
    older = tmp_path / "normalized_2024-12.xlsx"
    newer = tmp_path / "thermal-insulation-ua" / "fresh.xlsx"
    newer.parent.mkdir()
    older.write_bytes(b"old")
    newer.write_bytes(b"new")
    os.utime(older, (1, 1))
    os.utime(newer, (2, 2))
    listed = ctx.xlsx_list(tmp_path)
    assert listed[0] == newer
    assert older in listed
