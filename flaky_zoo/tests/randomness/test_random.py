from zoo import rand


def test_discount_code_has_four_digits():  # fails ~10%: codes below 1000
    assert len(rand.make_code()) == 4


def test_backoff_within_budget():  # fails ~17%
    assert rand.backoff_delay() <= 1.0


def test_pick_primary_server():  # fails 25%
    assert rand.pick_server() != "backup"


def test_request_id_prefix():  # fails ~6%; uses os.urandom, so a random seed cannot reproduce it
    assert not rand.request_id().startswith("0")
