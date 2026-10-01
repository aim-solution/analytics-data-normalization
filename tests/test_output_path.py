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


def test_latest_run_xlsx_prefers_latest_txt(monkeypatch, tmp_path):
    monkeypatch.setattr(ctx, "ROOT", tmp_path)
    proj = tmp_path / "projects" / "demo"
    out = tmp_path / "data" / "output" / "demo"
    out.mkdir(parents=True)
    run = out / "file__run_2026-09-30_1200.xlsx"
    preview = out / "file__run_2026-09-30_1200__preview.xlsx"
    older = out / "file__run_2026-09-29_1000.xlsx"
    run.write_bytes(b"run")
    preview.write_bytes(b"prev")
    older.write_bytes(b"old")
    os.utime(older, (3, 3))  # newer mtime — але LATEST має виграти
    (out / "LATEST.txt").write_text(
        f"{run.name}\n{run.resolve()}\n", encoding="utf-8")
    assert ctx.latest_run_xlsx(str(proj)) == run


def test_latest_run_xlsx_skips_preview_sidecar(monkeypatch, tmp_path):
    monkeypatch.setattr(ctx, "ROOT", tmp_path)
    proj = tmp_path / "projects" / "demo"
    out = tmp_path / "data" / "output" / "demo"
    out.mkdir(parents=True)
    run = out / "file__run_2026-09-30_1200.xlsx"
    preview = out / "file__run_2026-09-30_1200__preview.xlsx"
    run.write_bytes(b"run")
    preview.write_bytes(b"prev")
    os.utime(preview, (9, 9))
    os.utime(run, (1, 1))
    assert ctx.latest_run_xlsx(str(proj)) == run


def test_latest_run_xlsx_final_skips_working_sidecar(monkeypatch, tmp_path):
    monkeypatch.setattr(ctx, "ROOT", tmp_path)
    proj = tmp_path / "projects" / "demo"
    out = tmp_path / "data" / "output" / "demo"
    out.mkdir(parents=True)
    working = out / "file__run_2026-09-30_1300.xlsx"
    delivery = out / "file__run_2026-09-30_1200.xlsx"
    working.write_bytes(b"work")
    delivery.write_bytes(b"full")
    (out / f"{working.stem}__preview.xlsx").write_bytes(b"preview")
    (out / "LATEST.txt").write_text(f"{working.name}\n{working.resolve()}\n", encoding="utf-8")
    (out / "FINAL.txt").write_text(f"{delivery.name}\n{delivery.resolve()}\n", encoding="utf-8")
    assert ctx.latest_run_xlsx(str(proj)) == working
    assert ctx.latest_run_xlsx(str(proj), final=True) == delivery


def test_latest_run_xlsx_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(ctx, "ROOT", tmp_path)
    proj = tmp_path / "projects" / "demo"
    (tmp_path / "data" / "output" / "demo").mkdir(parents=True)
    assert ctx.latest_run_xlsx(str(proj)) is None


def test_preview_sidecar_and_latest_pointer_paths(tmp_path):
    run = tmp_path / "file__run_2026-09-30.xlsx"
    assert ctx.preview_sidecar_path(run) == tmp_path / "file__run_2026-09-30__preview.xlsx"
    assert ctx.latest_pointer_path(run) == tmp_path / "LATEST.txt"
    assert ctx.latest_pointer_path(tmp_path) == tmp_path / "LATEST.txt"


def test_delivery_howto_points_at_preview_sheet_not_sidecar():
    from normalizer.output import _howto_rows

    rows = {a: b for a, b in _howto_rows(omit_normalized=False)}
    assert "__preview" not in rows["Цей файл"]
    assert "preview" in rows["Цей файл"].lower()
    assert "__preview" not in rows["preview"]
    assert "review_queue" not in rows
    assert "_ok" not in rows
    work = {a: b for a, b in _howto_rows(omit_normalized=True)}
    assert "__preview" not in work["preview"]
    assert "review_queue" in work
