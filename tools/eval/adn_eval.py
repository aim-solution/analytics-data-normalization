"""Вибіркова звірка adn з еталоном — зовнішній інструмент, не частина adn CLI.

    python tools/eval/adn_eval.py sample plastics --n 30 --out 20 --seed 1
    python tools/eval/adn_eval.py run    data/eval/plastics-s1 --filter-model gemini-3.8-flash
    python tools/eval/adn_eval.py recon  data/eval/plastics-s1

sample — ключі вибірки (у ринку — стратифіковано за типом і напрямом еталону; поза ринком — випадково з
         сирого файлу), сирий файл лише з цими ключами (raw.xlsx) і зріз еталону (reference.xlsx).
run    — adn як зовнішня програма: filter → split → parse у власному проєкті вибірки, з нуля (--fresh).
recon  — звірка adn.xlsx з reference.xlsx лише за ключами вибірки; звіт — recon.txt.
Запускати з кореня репозиторію (шляхи ринків відносні до нього).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import polars as pl
from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).parent))
from markets import MARKETS, Market
from recon import RECON

EVAL_DIR = Path("data/eval")
KEYS_FILE = "sample.json"


def write_xlsx(frame: pl.DataFrame, path: Path) -> None:
    """Один аркуш, потоково (polars без xlsxwriter)."""
    book = Workbook(write_only=True)
    sheet = book.create_sheet("data")
    sheet.append(frame.columns)
    for row in frame.iter_rows():
        sheet.append(list(row))
    book.save(path)


def stratified(keys_by_stratum: dict[str, list[str]], n: int, rng: random.Random) -> list[str]:
    """По черзі з кожної страти: рідкісні типи потрапляють у вибірку навіть за малого n."""
    pools = {s: rng.sample(k, len(k)) for s, k in sorted(keys_by_stratum.items())}
    chosen: list[str] = []
    while len(chosen) < n and any(pools.values()):
        for stratum in list(pools):
            if pools[stratum] and len(chosen) < n:
                key = pools[stratum].pop()
                if key not in chosen:
                    chosen.append(key)
    return chosen


def cmd_sample(args: argparse.Namespace) -> None:
    market: Market = MARKETS[args.market]
    n = args.n if args.n is not None else market.defaults.get("n", 30)
    out_n = args.out if args.out is not None else market.defaults.get("out", 20)
    raw = pl.read_excel(market.raw).drop(market.drop_raw, strict=False)
    ref = market.read_reference(market.reference)
    raw_keys = market.raw_key(raw)
    ref_keys = market.ref_key(ref)
    present = set(raw_keys.to_list())
    ref = ref.with_columns(ref_keys.alias("_key"), market.ref_stratum(ref).alias("_stratum"))
    ref = ref.filter(pl.col("_key").is_in(list(present)))  # еталон може покривати ширший період

    # Страта ключа — тип з найбільшою кількістю позицій у ньому.
    strata = ref.group_by("_key", "_stratum").len().sort("len", descending=True).unique("_key", keep="first")
    by_stratum: dict[str, list[str]] = {}
    for key, stratum in zip(strata["_key"], strata["_stratum"], strict=True):
        by_stratum.setdefault(str(stratum), []).append(str(key))
    rng = random.Random(args.seed)
    inside = stratified(by_stratum, n, rng)
    outside_pool = sorted(present - set(ref["_key"].to_list()))
    outside = rng.sample(outside_pool, min(out_n, len(outside_pool)))

    chosen = set(inside) | set(outside)
    sample_raw = raw.filter(raw_keys.is_in(list(chosen)))
    sample_ref = ref.filter(pl.col("_key").is_in(inside)).drop("_key", "_stratum")
    target = Path(args.dir) if args.dir else EVAL_DIR / f"{market.name}-s{args.seed}-n{n}"
    if target.exists():
        sys.exit(f"{target} уже існує — оберіть інший --seed/--dir або видаліть його.")
    target.mkdir(parents=True)
    write_xlsx(sample_raw, target / "raw.xlsx")
    write_xlsx(sample_ref, target / "reference.xlsx")
    counts = {s: sum(k in inside for k in keys) for s, keys in by_stratum.items()}
    (target / KEYS_FILE).write_text(
        json.dumps(
            {
                "market": market.name,
                "seed": args.seed,
                "created": datetime.now().isoformat(timespec="seconds"),
                "raw_rows": sample_raw.height,
                "reference_rows": sample_ref.height,
                "strata": counts,
                "in": inside,
                "out": outside,
            },
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    print(
        f"{target}: ключів у ринку {len(inside)}, поза ринком {len(outside)}; "
        f"рядків сирого файлу {sample_raw.height}, еталону {sample_ref.height}"
    )
    for stratum, count in sorted(counts.items()):
        print(f"  {stratum}: {count} з {len(by_stratum[stratum])}")


def cmd_run(args: argparse.Namespace) -> None:
    sample = Path(args.sample)
    meta = json.loads((sample / KEYS_FILE).read_text(encoding="utf-8"))
    market = MARKETS[meta["market"]]
    config = Path(args.config) if args.config else market.config
    project = f"eval-{sample.name}"
    adn = shutil.which("adn") or str(Path(sys.executable).with_name("adn"))
    filtered, result = sample / "filtered.xlsx", sample / "adn.xlsx"
    log = (sample / "run.log").open("a", encoding="utf-8")
    log.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M} config {config}\n")
    steps = {
        "filter": ["-f", str(sample / "raw.xlsx"), "-o", str(filtered)],
        "split": ["-f", str(filtered), "-o", str(result)],
        "parse": ["-f", str(result), "--max-search", str(args.max_search)],
    }
    if "split" not in market.commands:  # ПДВ: parse одразу з результату filter
        steps["parse"] = ["-f", str(filtered), "-o", str(result), "--max-search", str(args.max_search)]
    for name in market.commands:
        env = dict(os.environ, COLUMNS="140", PYTHONUNBUFFERED="1")
        if name == "filter" and args.filter_model:
            env["LLM_MODEL_FILTER"] = args.filter_model
            if args.filter_prices:
                env["LLM_PRICE_INPUT_1M"], env["LLM_PRICE_OUTPUT_1M"] = args.filter_prices.split("/")
        if args.search_price:
            env["LLM_PRICE_SEARCH_1K"] = args.search_price
        command = [
            adn,
            market.source,
            name,
            project,
            "-c",
            str(config),
            *steps[name],
            "--max-calls",
            str(args.max_calls),
        ]
        if not args.resume:
            command.append("--fresh")
        print(f"→ {name}: {' '.join(command)}", flush=True)
        log.write(f"$ {' '.join(command)}\n")
        log.flush()
        done = subprocess.run(command, env=env, stdout=log, stderr=subprocess.STDOUT)
        if done.returncode != 0:
            sys.exit(f"{name} завершився з кодом {done.returncode}; див. {sample / 'run.log'}")
    print(f"Готово: {result}. Звірка: python tools/eval/adn_eval.py recon {sample}")


def cmd_recon(args: argparse.Namespace) -> None:
    sample = Path(args.sample)
    meta = json.loads((sample / KEYS_FILE).read_text(encoding="utf-8"))
    market = MARKETS[meta["market"]]
    result = Path(args.adn) if args.adn else sample / "adn.xlsx"
    lines = [
        f"Вибірка {sample.name} · ринок {market.name} · seed {meta['seed']} · результат {result.name}",
        "",
    ]
    lines += RECON[market.name](market, sample, result, meta)
    text = "\n".join(lines)
    print(text)
    (sample / "recon.txt").write_text(text + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("sample", help="зробити вибірку: raw.xlsx, reference.xlsx, sample.json")
    p.add_argument("market", choices=sorted(MARKETS))
    p.add_argument("--n", type=int, help="ключів у ринку (стратифіковано)")
    p.add_argument("--out", type=int, help="ключів поза ринком (перевірка filter)")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--dir", help=f"каталог вибірки (за замовчуванням {EVAL_DIR}/<ринок>-s<seed>-n<n>)")
    p.set_defaults(func=cmd_sample)

    p = sub.add_parser("run", help="прогнати adn (filter → split → parse) на вибірці")
    p.add_argument("sample")
    p.add_argument("--config", help="конфіг ринку (за замовчуванням — з markets.py)")
    p.add_argument("--max-calls", type=int, default=5000)
    p.add_argument("--max-search", type=int, default=50)
    p.add_argument("--filter-model", help="LLM_MODEL_FILTER, напр. gemini-3.8-flash")
    p.add_argument("--filter-prices", help="ціни filter-моделі «вхід/вихід» за 1M, напр. 0.75/3.75")
    p.add_argument("--search-price", default="14", help="LLM_PRICE_SEARCH_1K")
    p.add_argument("--resume", action="store_true", help="без --fresh: продовжити з кешів проєкту")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("recon", help="звірити adn.xlsx з еталоном вибірки")
    p.add_argument("sample")
    p.add_argument("--adn", help="інший файл результату (за замовчуванням <вибірка>/adn.xlsx)")
    p.set_defaults(func=cmd_recon)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
