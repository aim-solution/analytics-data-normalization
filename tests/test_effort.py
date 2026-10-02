from datetime import datetime, timedelta, timezone

from tools.effort import estimate, load_rates, mark, report_text, session_steps


def test_estimate_optimal_is_about_uniques_not_rows():
    rates = load_rates()
    small = estimate(rates, rows=200, uniques=100, decisions=4, measures=True)
    huge = estimate(rates, rows=60000, uniques=100, decisions=4, measures=True)
    assert small["manual_optimal_min"][1] == huge["manual_optimal_min"][1]
    assert huge["manual_naive_min"][1] > huge["manual_optimal_min"][1] * 10
    assert small["adn_min"][1] < small["manual_optimal_min"][1]


def test_band_is_about_double():
    rates = load_rates()
    out = estimate(rates, rows=100, uniques=10, decisions=2, measures=False)
    lo, mid, hi = out["adn_min"]
    assert lo == mid / 2
    assert hi == mid * 2


def test_mark_session_and_human_report(tmp_path):
    proj = tmp_path / "projects" / "demo"
    first = mark(proj, "Дивлюсь шапку і шукаю поле опису")
    second = mark(proj, "Лишаю рядки, де в описі є потрібний товар")
    done = mark(proj, "Здача готова", done=True)
    assert first["session"] == second["session"] == done["session"]
    text = report_text([first, second, done])
    assert "Дивлюсь шапку" in text
    assert "adn run" not in text
    again = mark(proj, "Нова сесія")
    assert again["session"] != first["session"]


def test_steps_use_gaps():
    t0 = datetime(2026, 10, 2, 9, 0, tzinfo=timezone.utc)
    events = [
        {"ts": t0.isoformat(), "human": "Старт"},
        {"ts": (t0 + timedelta(minutes=4)).isoformat(), "human": "Фільтр"},
    ]
    steps = session_steps(events)
    assert steps[0][0] == 0
    assert steps[1] == (240, "Фільтр")
