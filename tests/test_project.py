from adn.ctx import ROOT
from adn.project_ops import check_project, init_project


def test_template_has_no_pilot_knowledge():
    template = ROOT / "projects" / "_template"
    blob = "\n".join(p.read_text(encoding="utf-8") for p in template.glob("*.yaml"))
    assert "6806" not in blob
    assert "PAROC other" not in blob
    assert "thermal-insulation" not in blob
    assert "CHANGE_ME" in (template / "source.yaml").read_text(encoding="utf-8")


def test_check_template_placeholders():
    errs = check_project(str(ROOT / "projects" / "_template"))
    assert any("не заповнено" in e or "CHANGE_ME" in e for e in errs)


def test_check_pilot_yaml():
    errs = check_project(str(ROOT / "projects" / "thermal-insulation-ua"))
    assert errs == []


def test_init_project_not_a_pilot_copy(tmp_path, monkeypatch):
    monkeypatch.setattr("adn.project_ops.ROOT", tmp_path)
    dest = tmp_path / "projects" / "dry-mixes-ua"
    dest.parent.mkdir(parents=True)
    # шаблон лишається в репо
    monkeypatch.setattr("adn.project_ops.TEMPLATE", ROOT / "projects" / "_template")
    created = init_project("dry-mixes-ua", "Сухі суміші",
                           columns={"description": "CCD_SD_TXT", "hs_code": "TV"},
                           keywords=["цемент"])
    assert created.name == "dry-mixes-ua"
    filters = (created / "filters.yaml").read_text(encoding="utf-8")
    assert "6806" not in filters
    assert "цемент" in filters
    assert (created / "var").is_dir()
    assert (created / "dict").is_dir()
    assert list((created / "dict").glob("*.csv")) == []


def test_check_missing_input_column(tmp_path):
    import openpyxl
    xlsx = tmp_path / "sample.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["OTHER", "COL"])
    ws.append(["a", "b"])
    wb.save(xlsx)
    errs = check_project(str(ROOT / "projects" / "thermal-insulation-ua"), str(xlsx))
    assert any("немає колонок" in e for e in errs)
