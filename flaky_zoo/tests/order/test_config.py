from zoo import state


def test_default_not_debug():
    assert state.SETTINGS["debug"] is False


def test_enable_debug():  # polluter: changes global settings and never restores them
    state.SETTINGS["debug"] = True
    assert state.SETTINGS["debug"]
