"""Packs the PyInstaller binary into the zip analysts download.

The zip holds one folder, ADN/: the binary, a launcher (start.command / start.bat) and the
workspace that `adn init` creates (.env, configs/, docs/, data/). The workspace comes from the
binary itself, so the layout cannot drift from what `adn init` does.

    python scripts/package.py --binary dist/adn --launcher packaging/start.command --name adn-v0.5.0-macos-arm64
"""

from __future__ import annotations

import argparse
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

TOP = "ADN"
REQUIRED = (
    ".env",
    ".adn-workspace.yml",  # версія папки: наступний реліз оновить docs/ і приклади сам
    "configs/examples/pdv/pet-feed.config.yaml",
    "configs/examples/customs/thermal-insulation.config.yaml",
    "configs/examples/generic-annotated.config.yaml",
    "docs/cheatsheet.md",
    "docs/config-guide.md",
    "data/input/",
    "data/output/",
)


def stage(binary: Path, launcher: Path, work: Path) -> Path:
    root = work / TOP
    shutil.rmtree(work, ignore_errors=True)
    root.mkdir(parents=True)
    exe = root / ("adn.exe" if binary.suffix == ".exe" else "adn")
    shutil.copy2(binary, exe)
    shutil.copy2(launcher, root / launcher.name)
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    (root / launcher.name).chmod(0o755)
    subprocess.run([str(exe), "init", str(root)], check=True, stdout=subprocess.DEVNULL)
    return root


def make_zip(root: Path, target: Path) -> None:
    """Zip with empty folders and file modes (exec bit) preserved."""
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(root.rglob("*")):
            arcname = f"{TOP}/{path.relative_to(root).as_posix()}"
            if path.is_dir():
                info = zipfile.ZipInfo(arcname + "/")
                info.external_attr = (0o40755 << 16) | 0x10
                archive.writestr(info, b"")
            else:
                archive.write(path, arcname)


def verify(target: Path, launcher_name: str, exe_name: str) -> None:
    with zipfile.ZipFile(target) as archive:
        names = set(archive.namelist())
        missing = [r for r in REQUIRED if f"{TOP}/{r}" not in names]
        for needed in (exe_name, launcher_name):
            if f"{TOP}/{needed}" not in names:
                missing.append(needed)
        if missing:
            sys.exit(f"zip is missing: {', '.join(missing)}")
        if not launcher_name.endswith(".bat"):
            for needed in (exe_name, launcher_name):
                mode = archive.getinfo(f"{TOP}/{needed}").external_attr >> 16
                if not mode & stat.S_IXUSR:
                    sys.exit(f"{needed} lost its executable bit in the zip")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--launcher", type=Path, required=True)
    parser.add_argument("--name", required=True, help="zip name without .zip")
    parser.add_argument("--out", type=Path, default=Path("dist"))
    args = parser.parse_args()

    root = stage(args.binary, args.launcher, args.out / "stage")
    exe_name = "adn.exe" if args.binary.suffix == ".exe" else "adn"
    # The packaged binary must find its own bundled templates.
    example = root / "configs/examples/pdv/pet-feed.config.yaml"
    subprocess.run([str(root / exe_name), "check-config", str(example)], check=True, stdout=subprocess.DEVNULL)

    target = args.out / f"{args.name}.zip"
    make_zip(root, target)
    verify(target, args.launcher.name, exe_name)
    print(f"Packaged: {target} ({target.stat().st_size / 1_000_000:.0f} MB)")


if __name__ == "__main__":
    main()
