from zoo import rand


def test_first_tag_is_alpha():
    tags = {"alpha", "beta", "gamma"}
    assert next(iter(tags)) == "alpha"


def test_names_csv():
    assert ",".join({"x", "y"}) == "x,y"


def test_dedupe_keeps_order():
    assert rand.dedupe(["b", "a", "b"]) == ["b", "a"]
