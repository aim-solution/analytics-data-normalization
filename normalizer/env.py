"""Мінімальний завантажувач .env — без зовнішніх залежностей.

Значення з .env НЕ перекривають те, що вже є в оточенні: змінна, задана в шелі
або в CI, завжди виграє у файлу.
"""
import os

_BOOL_TRUE = {"1", "true", "yes", "on", "так"}


def load_env(path=None, override=False):
    path = path or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if not os.path.exists(path):
        return {}
    loaded = {}
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            val = val.strip().strip('"').strip("'")
            if override or key not in os.environ:
                os.environ[key] = val
            loaded[key] = val
    return loaded


def get(name, default=None):
    v = os.environ.get(name)
    return default if v is None or v == "" else v


def get_bool(name, default=False):
    v = os.environ.get(name)
    return default if v is None or v == "" else v.strip().lower() in _BOOL_TRUE


def get_float(name, default):
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default
