from zoo import state


def test_mode_defaults_to_dev():
    assert state.current_mode() == "dev"
