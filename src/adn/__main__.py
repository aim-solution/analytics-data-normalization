import sys

# Windows defaults to a legacy code page when output is redirected; the CLI prints Ukrainian text.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

from adn.cli import app  # noqa: E402

app()
