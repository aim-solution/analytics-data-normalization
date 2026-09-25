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


def test_reporter_noop_without_callback():
    r = Reporter(None)
    r.phase("Читання")
    r.step("Читання", 1, 10)
