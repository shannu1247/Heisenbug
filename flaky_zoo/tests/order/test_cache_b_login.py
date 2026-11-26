from zoo import state


def test_login_sets_user():  # polluter: leaves a user in the global cache
    state.login("admin")
    assert state.CACHE["user"] == "admin"
