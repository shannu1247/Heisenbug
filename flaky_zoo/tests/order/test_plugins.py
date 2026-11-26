from zoo import state


def test_no_plugins_registered():
    assert state.REGISTRY == []
