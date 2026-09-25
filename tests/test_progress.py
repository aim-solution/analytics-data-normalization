from normalizer.progress import Reporter


def test_reporter_throttles_and_always_sends_first_and_last():
    seen = []
    r = Reporter(seen.append, every=5)
    r.phase("Словник", total=12)
    for i in range(1, 13):
        r.step("Словник", i, 12)
    dones = [e["done"] for e in seen if e["phase"] == "Словник"]
    assert 0 in dones
    assert 1 in dones
    assert 12 in dones
    assert 5 in dones
    assert 3 not in dones


def test_unknown_wait_clears_count():
    from rich.progress import Progress

    from adn.cli import _set_progress

    bar = Progress(console=None, auto_refresh=False)
    task = bar.add_task("Прогін", total=10, completed=4)
    _set_progress(bar, task, "Запит до LLM", None, 0)
    current = next(t for t in bar.tasks if t.id == task)
    assert current.total is None
    assert current.completed == 0
    assert current.description == "Запит до LLM"
    _set_progress(bar, task, "Словник", 12, 3)
    assert current.total == 12
    assert current.completed == 3


def test_reporter_noop_without_callback():
    r = Reporter(None)
    r.phase("Читання")
    r.step("Читання", 1, 10)
