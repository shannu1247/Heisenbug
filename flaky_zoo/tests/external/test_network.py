from zoo import net


def test_fetch_exchange_rate():
    assert net.fetch_status() == 200


def test_resolve_api_host():
    assert net.resolve().count(".") == 3
