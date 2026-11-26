import os

from zoo import state


def test_switch_to_prod():  # polluter: sets an env var and never removes it
    os.environ["ZOO_MODE"] = "prod"
    assert state.current_mode() == "prod"
