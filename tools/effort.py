"""Замір часу на етапі розробки. Не команда щоденної роботи аналітика.

Оцінка людини — припущення з tools/effort_rates.yaml (похибка близько ×2).
Журнал агента — projects/<id>/var/agent_effort.jsonl, людською мовою, від старту до здачі.
"""
from __future__ import annotations

import argparse
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

RATES = Path(__file__).with_name("effort_rates.yaml")
LOG_NAME = "agent_effort.jsonl"


def load_rates(path: Path | None = None) -> dict:
    return yaml.safe_load((path or RATES).read_text(encoding="utf-8"))


def _band(minutes: float) -> tuple[float, float, float]:
    return minutes / 2, minutes, minutes * 2


def estimate(rates: dict, *, rows: int, uniques: int, decisions: int,
             measures: bool) -> dict:
    """Хвилини людини. measures=True, коли з опису треба зняти кілька чисел."""
    once = rates["once_min"]
    each = rates["each_sec"]
    adn = (once["see_file"] + once["set_filter"] + once["spot_dropped"]
           + once["spot_delivery"] + (once["check_measures"] if measures else 0)
           + decisions * each["decision"] / 60)
    per_unique = each["manual_measure"] if measures else each["manual_enum"]
    per_row = each["naive_measure"] if measures else each["naive_enum"]
    optimal = (once["manual_setup"] + once["manual_qa"]
               + (once["manual_formula"] if measures else 0)
               + uniques * per_unique / 60)
    naive = once["manual_setup"] + rows * per_row / 60
    return {
        "adn_min": _band(adn),
        "manual_optimal_min": _band(optimal),
        "manual_naive_min": _band(naive),
    }


def _fmt(band: tuple[float, float, float]) -> str:
    lo, mid, hi = band
    return f"{_hm(mid)}  (від {_hm(lo)} до {_hm(hi)})"


def _hm(minutes: float) -> str:
    if minutes < 1:
        return f"{round(minutes * 60)} с"
    total = int(round(minutes))
    h, m = divmod(total, 60)
    if h:
        return f"{h} год {m} хв"
    return f"{m} хв"


def log_path(project: Path) -> Path:
    return project / "var" / LOG_NAME


def mark(project: Path, human: str, *, done: bool = False) -> dict:
    path = log_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    prev = _read(path)
    if prev and not prev[-1].get("done"):
        session = prev[-1]["session"]
    else:
        session = uuid.uuid4().hex[:8]
    event = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "session": session,
        "human": human.strip(),
        "done": done,
    }
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")
    return event


def _read(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def last_session(events: list[dict]) -> list[dict]:
    if not events:
        return []
    sid = events[-1]["session"]
    return [e for e in events if e["session"] == sid]


def session_steps(events: list[dict]) -> list[tuple[float, str]]:
    """Секунди від попередньої позначки і людський опис кроку."""
    steps = []
    prev = None
    for e in events:
        ts = datetime.fromisoformat(e["ts"])
        gap = 0.0 if prev is None else (ts - prev).total_seconds()
        prev = ts
        steps.append((gap, e["human"]))
    return steps


def report_text(events: list[dict], estimate_result: dict | None = None) -> str:
    session = last_session(events)
    lines = ["Журнал агента (людською мовою, не команди)"]
    if not session:
        lines.append("Позначок ще немає.")
    else:
        steps = session_steps(session)
        total = (datetime.fromisoformat(session[-1]["ts"])
                 - datetime.fromisoformat(session[0]["ts"])).total_seconds()
        for gap, human in steps:
            lines.append(f"  {_hm(gap / 60):>10}  {human}")
        lines.append(f"Від початку до останньої позначки: {_hm(total / 60)}")
        if not session[-1].get("done"):
            lines.append("Сесію ще не закрито позначкою здачі.")
    if estimate_result:
        lines += [
            "",
            "Людина, припущення (середина і діапазон ×2, не секундомір)",
            f"  З нашим інструментом:     {_fmt(estimate_result['adn_min'])}",
            f"  Лише Excel, оптимально:   {_fmt(estimate_result['manual_optimal_min'])}",
            f"  Лише Excel, кожен рядок:  {_fmt(estimate_result['manual_naive_min'])}",
            "Оптимально: унікальні описи розмітити один раз і розтягнути на рядки.",
            "Похибка груба, близько двох разів. Це не замір роботи аналітика.",
        ]
    return "\n".join(lines)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Замір часу розробки, не щоденний adn")
    sub = ap.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("mark", help="позначка людською мовою")
    m.add_argument("--project", type=Path, required=True)
    m.add_argument("--human", required=True)
    m.add_argument("--done", action="store_true")

    r = sub.add_parser("report", help="журнал агента і, якщо є лічильники, оцінка людини")
    r.add_argument("--project", type=Path, required=True)
    r.add_argument("--rows", type=int)
    r.add_argument("--uniques", type=int)
    r.add_argument("--decisions", type=int)
    r.add_argument("--measures", action="store_true")

    e = sub.add_parser("estimate", help="лише припущення, без журналу")
    e.add_argument("--rows", type=int, required=True)
    e.add_argument("--uniques", type=int, required=True)
    e.add_argument("--decisions", type=int, required=True)
    e.add_argument("--measures", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "mark":
        ev = mark(args.project, args.human, done=args.done)
        print(ev["human"])
        return
    rates = load_rates()
    est = None
    if args.cmd == "estimate" or args.rows is not None:
        if args.uniques is None or args.decisions is None:
            raise SystemExit("для оцінки потрібні --rows --uniques --decisions")
        est = estimate(rates, rows=args.rows, uniques=args.uniques,
                       decisions=args.decisions, measures=args.measures)
    if args.cmd == "estimate":
        print(report_text([], est))
        return
    print(report_text(_read(log_path(args.project)), est))


if __name__ == "__main__":
    main()
