from zoo import resources


def test_checkout_connection():  # never releases: the 4th run in one process fails
    assert resources.POOL.acquire() >= 0


def test_write_audit_log(tmp_path):
    resources.open_audit_log(tmp_path / "audit.log").write("x")
    assert len(resources.OPEN_HANDLES) <= 3


def test_subscribe_listener():
    resources.on_event(lambda e: None)
    assert len(resources.LISTENERS) < 4
