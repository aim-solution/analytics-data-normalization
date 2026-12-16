#!/usr/bin/env bash
# Builds a single-file `adn` executable for the current OS/arch into dist/.
# PyInstaller does not cross-compile: build on the platform the analysts use.
set -euo pipefail
cd "$(dirname "$0")/.."

uv run --with pyinstaller pyinstaller \
  --onefile --name adn --clean --noconfirm \
  --collect-all fastexcel --collect-all polars --collect-all google.genai --collect-data adn --copy-metadata readchar \
  --paths src \
  src/adn/__main__.py

echo "Built: dist/adn"
