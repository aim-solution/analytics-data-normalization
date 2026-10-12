"""Контекст CLI: .env, профіль, шляхи."""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

from normalizer.env import get_bool, load_env

ROOT = Path(__file__).resolve().parents[2]


def boot():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    utf8_streams()
    load_env(str(ROOT / ".env"))


def utf8_streams() -> None:
    """Windows без справжньої консолі (пайп, IDE) пише в cp1252 і падає на кирилиці."""
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if enc == "utf8" or not hasattr(stream, "reconfigure"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def rel(path: str | Path) -> str:
    """Шлях для людини: від кореня репозиторію, поза ним — від ~, інакше як є."""
    p = Path(path).resolve()
    for base, prefix in ((ROOT, ""), (Path.home(), "~/")):
        try:
            return prefix + p.relative_to(base).as_posix()
        except ValueError:
            continue
    return str(p)


def shell_arg(path: str | Path) -> str:
    """rel() у лапках, якщо в шляху є пробіл чи дужки — щоб команду можна було скопіювати."""
    s = rel(path)
    return f'"{s}"' if any(c in s for c in " ()&;") else s


def project_title(path: str | Path) -> str:
    import yaml
    path = Path(path)
    try:
        meta = yaml.safe_load((path / "project.yaml").read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return path.name
    return str(meta.get("title") or path.name)


def list_projects() -> list[tuple[str, str]]:
    """(projects/<id>, назва) для кожного профілю, крім службових _template тощо."""
    root = ROOT / "projects"
    if not root.is_dir():
        return []
    return [
        (f"projects/{p.name}", project_title(p))
        for p in sorted(root.iterdir())
        if p.is_dir() and not p.name.startswith((".", "_"))
    ]


def use_cache() -> bool:
    return get_bool("ADN_USE_CACHE", get_bool("NORMALIZER_USE_CACHE", True))


def resolve_project(explicit: str | None) -> str:
    if not explicit:
        raise SystemExit("потрібен --project")
    p = Path(explicit)
    if not p.is_absolute():
        p = (ROOT / p).resolve()
    if not p.is_dir():
        raise SystemExit(f"Немає профілю: {rel(p)}")
    return str(p)


def looks_like_gold(path: str) -> bool:
    try:
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        gold = False
        for name in wb.sheetnames:
            hdr = [c.value for c in next(wb[name].iter_rows(max_row=1))]
            names = {str(h) for h in hdr if h}
            if {"Product name", "Subbrand", "KD"} <= names:
                gold = True
                break
        wb.close()
        return gold
    except Exception:
        return False


def xlsx_list(folder: Path) -> list[Path]:
    """xlsx у каталозі та підкаталогах, новіші спочатку."""
    if not folder.is_dir():
        return []
    files = [
        p for p in folder.rglob("*.xlsx")
        if not p.name.startswith("~$")
    ]
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def output_dir(project_path: str, *, create: bool = True) -> Path:
    folder = ROOT / "data" / "output" / Path(project_path).name
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    return folder


def preview_sidecar_path(run_xlsx: str | Path) -> Path:
    """Сусідній легкий *__preview.xlsx біля робочого прогону (не здачі)."""
    dest = Path(run_xlsx)
    return dest.with_name(f"{dest.stem}__preview.xlsx")


def latest_pointer_path(run_xlsx_or_dir: str | Path) -> Path:
    """LATEST.txt у теці прогону."""
    return _pointer_path(run_xlsx_or_dir, "LATEST.txt")


def final_pointer_path(run_xlsx_or_dir: str | Path) -> Path:
    """FINAL.txt — остання здача adn run --full. Робочий прогін його не затирає."""
    return _pointer_path(run_xlsx_or_dir, "FINAL.txt")


def _pointer_path(run_xlsx_or_dir: str | Path, name: str) -> Path:
    path = Path(run_xlsx_or_dir)
    folder = path if path.suffix == "" else path.parent
    return folder / name


def is_preview_sidecar(path: Path) -> bool:
    return Path(path).stem.endswith("__preview")


def _path_from_pointer(folder: Path, pointer: Path) -> Path | None:
    if not pointer.is_file():
        return None
    lines = [ln.strip() for ln in pointer.read_text(encoding="utf-8").splitlines() if ln.strip()]
    candidates: list[Path] = []
    if len(lines) >= 2:
        candidates.append(Path(lines[1]))
    if lines:
        candidates.append(folder / lines[0])
    for cand in candidates:
        if cand.is_file() and not is_preview_sidecar(cand):
            return cand
    return None


def latest_run_xlsx(project_path: str, *, final: bool = False) -> Path | None:
    """Останній прогін (LATEST.txt) або остання здача (FINAL.txt).

    Без вказівника: найновіший *__run_*.xlsx. Для здачі — лише файл без сусіднього
    *__preview.xlsx (його пише робочий прогін, не adn run --full).
    """
    folder = output_dir(project_path, create=False)
    if not folder.is_dir():
        return None
    pointer = final_pointer_path(folder) if final else latest_pointer_path(folder)
    hit = _path_from_pointer(folder, pointer)
    if hit is not None:
        return hit
    runs = [
        p for p in folder.glob("*__run_*.xlsx")
        if not p.name.startswith("~$") and not is_preview_sidecar(p)
        and (not final or not preview_sidecar_path(p).is_file())
    ]
    if not runs:
        return None
    return max(runs, key=lambda p: p.stat().st_mtime)


def default_output(project_path: str, input_path: str, *, kind: str = "run",
                   create: bool = True) -> Path:
    """Новий файл на кожен прогін: data/output/<проєкт>/<вхід>__<kind>_<дата-час>.xlsx

    Не пише в плоский data/output/ і не перезаписує normalized_2024-12.xlsx.
    Дата в імені — час прогону, не дата в назві сирого файла (та часто день вивантаження).
    """
    stem = Path(input_path).stem
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    return output_dir(project_path, create=create) / f"{stem}__{kind}_{stamp}.xlsx"


def resolve_write_path(path: Path, *, overwrite: bool) -> Path:
    """Якщо файл є і overwrite=False — сусіднє ім'я з часовою міткою."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if overwrite or not path.exists():
        return path
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    alt = path.with_name(f"{path.stem}__{stamp}{path.suffix}")
    n = 2
    while alt.exists():
        alt = path.with_name(f"{path.stem}__{stamp}_{n}{path.suffix}")
        n += 1
    return alt


def pick_output(explicit: Path | None, project_path: str, input_path: str, *,
                yes: bool, kind: str = "run") -> tuple[Path, Path | None]:
    """Повертає (шлях запису, шлях який відхилили бо вже існував)."""
    if explicit:
        dest = Path(explicit)
        if dest.exists() and not yes:
            suggested = default_output(project_path, input_path, kind=kind, create=False)
            raise SystemExit(
                f"Файл уже є: {rel(dest)}\n"
                f"Не перезаписую старий прогін (дата файла — попередній запуск).\n"
                f"Новий шлях: {rel(suggested)}\n"
                f"Або повторіть з --yes, щоб перезаписати."
            )
        dest.parent.mkdir(parents=True, exist_ok=True)
        return dest, None
    dest = default_output(project_path, input_path, kind=kind)
    actual = resolve_write_path(dest, overwrite=False)
    return actual, None
