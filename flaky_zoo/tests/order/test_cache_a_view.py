from zoo import state


def test_user_absent():
    assert "user" not in state.CACHE
