from zoo import state


def test_register_plugin():  # polluter, in a different file from its victim
    state.register_plugin("csv-export")
    assert "csv-export" in state.REGISTRY
