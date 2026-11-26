from zoo.state import Counter


def test_counter_starts_at_zero():
    assert Counter.instances == 0


def test_create_counter():  # polluter: the class attribute keeps counting
    Counter()
    assert Counter.instances >= 1
