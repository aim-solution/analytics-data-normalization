from adn.group import add_text, build_clusters, fold, key_exact, skeleton


def test_texts_that_differ_only_in_digits_share_a_cluster():
    assert skeleton("AnimAll Snack 500 г") == skeleton("AnimAll Snack 80 г")
    texts = {}
    add_text(texts, "AnimAll Snack для собак 500 г")
    add_text(texts, "AnimAll Snack для собак 80 г")
    add_text(texts, "AnimAll Snack для собак 500 г")
    clusters = build_clusters(texts)
    assert len(clusters) == 1
    assert clusters[0].count == 3
    assert "500" in clusters[0].representative


def test_exact_key_keeps_digits():
    assert key_exact("IZOVAT 30") != key_exact("IZOVAT 100")
    assert skeleton("IZOVAT 30") == skeleton("IZOVAT 100")
    assert fold("ІZОVАТ") == fold("IZOVAT")
    assert "30" in key_exact("R30")
    assert "#" in skeleton("R30")


def test_per_text_product_codes_share_skeleton():
    a = "Металопрофіль ТП 20 поліестер 0,45 мм"
    b = "Металопрофіль ТП 60 поліестер 0,45 мм"
    assert skeleton(a) == skeleton(b)
    assert key_exact(a) != key_exact(b)
