#!/usr/bin/env python3
"""Сумісність з 0.1.0-alpha. Новий вхід: ``adn run``.

  python3 run.py --input AIM_2025-01-12_01_ТІМ.xlsx

Без ``--output`` пише новий файл у ``data/output/<проєкт>/<вхід>__run_<дата-час>.xlsx``.
Старий шлях на кшталт ``normalized_2024-12.xlsx`` не перезаписує без ``--yes``.

Значення за замовчуванням беруться з .env (див. .env.example).
Прапорець командного рядка завжди перекриває .env.
"""
import argparse, os, sys
from pathlib import Path

from normalizer.env import load_env, get, get_bool
from normalizer.pipeline import run


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default=get("NORMALIZER_PROJECT"),
                    help="профіль проєкту (типово з NORMALIZER_PROJECT)")
    ap.add_argument("--input", nargs="+",
                    help="xlsx (можна маскою; тимчасові файли Excel ~$... ігноруються)")
    ap.add_argument("--output")
    ap.add_argument("--yes", action="store_true",
                    help="перезаписати --output, якщо файл уже є")
    ap.add_argument("--check-llm", action="store_true",
                    help="один тестовий виклик LLM і вихід — перевірка конфігурації")
    ap.add_argument("--llm", default=get("LLM_PROVIDER", "none"), choices=["none", "vertex"],
                    help="трек Б (типово з LLM_PROVIDER)")
    ap.add_argument("--no-cache", action="store_true",
                    help="ігнорувати кеш патернів; потрібно після зміни словників")
    a = ap.parse_args()

    if a.check_llm:
        from normalizer.extract_llm import get as get_llm
        try:
            llm = get_llm(a.llm)
        except RuntimeError as e:
            print(f"Конфігурація: {e}", file=sys.stderr)
            return 2
        if not hasattr(llm, "ping"):
            print(f"Провайдер {llm.name}: перевіряти нічого, мережевих викликів немає")
            return 0
        print(f"Провайдер : {llm.name}")
        print(f"Проєкт    : {llm.project}")
        print(f"Регіон    : {llm.location}")
        print(f"Ендпоінт  : {llm.endpoint}")
        print(f"Модель    : {llm.model}")
        err = llm.ping()
        print("\nРезультат :", "OK" if not err else f"ПОМИЛКА\n{err}")
        return 0 if not err else 1

    if not a.project:
        ap.error("не задано --project і немає NORMALIZER_PROJECT у .env")
    if not a.input:
        ap.error("потрібен --input")
    # Excel тримає відкритий файл заблокованим двійником ~$<ім'я>.xlsx — маска його ловить
    inputs = [f for f in a.input if not os.path.basename(f).startswith("~$")]
    if len(inputs) != 1:
        ap.error(f"потрібен рівно один вхідний файл, отримано: {inputs or a.input}")
    a.input = inputs[0]
    use_cache = get_bool("NORMALIZER_USE_CACHE", True) and not a.no_cache

    from adn.ctx import pick_output
    try:
        dest, _ignored = pick_output(
            Path(a.output) if a.output else None,
            a.project, a.input, yes=a.yes, kind="run",
        )
    except SystemExit as e:
        print(e, file=sys.stderr)
        return 2

    try:
        s = run(a.project, a.input, str(dest), llm_provider=a.llm, use_cache=use_cache)
    except RuntimeError as e:                 # конфігурація — не привід для трасування стека
        print(f"Помилка конфігурації: {e}", file=sys.stderr)
        return 2
    w = max(len(k) for k in s)
    for k, v in s.items():
        print(f"{k:<{w}} : {v}")
    print(f"{'Записано':<{w}} : {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
