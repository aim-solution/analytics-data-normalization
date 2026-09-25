"""Сім перевірок кандидата LLM (FR-LLM-04)."""
from types import SimpleNamespace

from normalizer.extract_rules import SubbrandMatcher
from normalizer.learn import Candidate, LearningLoop
from normalizer.textnorm import fold


def _loop():
    project = SimpleNamespace(
        taxonomy={"IZOVAT 100": {}, "Penoplex General 150": {}, "no data": {}},
        rules={"llm": {
            "blocked_subbrands": ["no data", "PAROC other"],
            "max_alias_len": 40,
            "max_alias_document_frequency": 0.30,
            "max_digit_share": 0.7,
            "min_support": 1,
            "enum_shortlist": 40,
            "stop_after_barren_iterations": 2,
            "max_iterations": 5,
            "batch": 20,
        }},
    )
    matcher = SubbrandMatcher({fold("IZOVAT 100"): {"subbrand": "IZOVAT 100"}})
    return LearningLoop(project, matcher, llm=None, corpus=())


def _check(alias, subbrand, sample, residual=None, resolved=None, is_new=False):
    loop = _loop()
    c = Candidate(alias, subbrand, sample=sample, is_new=is_new)
    residual = residual or [sample]
    resolved = resolved or []
    ok = loop._check(c, residual, resolved)
    return ok, c.reason


def test_confirm_blocks_call():
    from normalizer.learn import LlmCancelled, describe_llm_plan

    class Boom:
        name = "vertex"
        model = "gemini-2.5-flash"
        location = "us-central1"

        def extract_each(self, pairs):
            raise AssertionError("мережу викликати не можна")

    loop = _loop()
    loop.llm = Boom()
    loop.max_iterations = 1
    loop.batch = 2
    loop.confirm = lambda plan: False
    text = describe_llm_plan(Boom(), [{
        "fragment": "Фармина корм 3кг", "cluster": 10, "enum_size": 6,
    }], 400)
    assert "gemini-2.5-flash" in text
    assert "Викликів   : 1" in text
    assert "ще не надіслано" in text
    try:
        loop.run(["Фармина корм 3кг"], [])
    except LlmCancelled as e:
        assert "Фармина" in str(e) or "Фармина" in e.args[0]
    else:
        raise AssertionError("очікували скасування")


def test_diverse_samples_one_cluster_per_subbrand():
    frags = (
        ["Фарміна дог сух N&D 2,5 kg"] * 5
        + ["Фарміна дог сух FUN 20 kg"] * 4
        + ["AnimAll Snack вуха 500 г"] * 3
        + ["ХВОСТИК корм вологий 100 г"] * 2
    )
    loop = _loop()
    loop.p.taxonomy = {"Фармина": {}, "AnimAll": {}, "ХВОСТИК": {}}
    loop.batch = 3
    reps = loop._representatives(frags, set())
    texts = [sample for _key, sample, _size in reps]
    assert sum("Фармін" in text for text in texts) == 1
    assert any("AnimAll" in text for text in texts)
    assert any("ХВОСТИК" in text for text in texts)


def test_reject_missing_subbrand():
    ok, reason = _check("FOO", "Вигаданий бренд", "плити FOO 1000х600х50")
    assert not ok
    assert "таксономії" in reason


def test_reject_blocked_no_data():
    ok, reason = _check("rock wool", "no data", "плити rock wool 1000х600х50")
    assert not ok
    assert "заглушка" in reason


def test_reject_invented_alias():
    ok, reason = _check("SUPERWOOL", "IZOVAT 100", "плити IZOVAT 100 1000х600х100")
    assert not ok
    assert "немає у фрагменті" in reason


def test_reject_generic_word():
    resolved = [
        ("плити мінеральної вати IZOVAT 100 1000х600х100", "IZOVAT 100"),
        ("плити мінеральної вати PNP 150 1185х585х30", "Penoplex General 150"),
    ]
    ok, reason = _check(
        "мінеральної", "IZOVAT 100",
        "плити мінеральної вати IZOVAT 100 1000х600х100",
        residual=["плити мінеральної вати IZOVAT 100 1000х600х100"],
        resolved=resolved,
    )
    assert not ok
    assert "родове слово" in reason


def test_reject_article_digits():
    ok, reason = _check("00586000", "IZOVAT 100", "артикул 00586000 IZOVAT 100")
    assert not ok
    assert "артикул" in reason


def test_reject_too_long():
    alias = "плити теплоізоляційні мінераловатні на синтетичному"
    ok, reason = _check(alias, "IZOVAT 100", alias + " IZOVAT 100 1000х600х100")
    assert not ok
    assert "задовгий" in reason


def test_reject_already_in_dictionary():
    ok, reason = _check("IZOVAT 100", "IZOVAT 100", "плити IZOVAT 100 1000х600х100")
    assert not ok
    assert "уже у словнику" in reason


def test_accept_specific_alias():
    sample = "плити (XPS) PNP 150 W 1185х585х30"
    ok, reason = _check(
        "PNP", "Penoplex General 150", sample,
        residual=[sample],
        resolved=[("IZOVAT 100 1000х600х100", "IZOVAT 100")],
    )
    assert ok, reason
