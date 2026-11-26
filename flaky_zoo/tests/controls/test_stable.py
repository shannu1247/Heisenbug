"""Controls: these look suspicious but are written correctly. They must NEVER be called flaky."""

import random
import threading
from datetime import datetime, timezone

import pytest

from zoo import clock, resources, state


def test_seeded_random_is_repeatable():
    a, b = random.Random(42), random.Random(42)
    assert [a.random() for _ in range(3)] == [b.random() for _ in range(3)]


def test_sorted_set():
    assert sorted({"b", "a", "c"}) == ["a", "b", "c"]


def test_weekend_with_injected_date():
    assert clock.is_weekend(datetime(2026, 3, 14))


def test_epoch_in_explicit_utc():
    assert datetime.fromtimestamp(0, timezone.utc).year == 1970


@pytest.fixture
def clean_cache():
    state.CACHE.clear()
    yield
    state.CACHE.clear()


def test_cache_with_cleanup(clean_cache):
    state.login("guest")
    assert state.CACHE == {"user": "guest"}


def test_write_in_tmp_path(tmp_path):
    p = tmp_path / "out.txt"
    p.write_text("ok")
    assert p.read_text() == "ok"


def test_pool_acquire_release():
    pool = resources.Pool(size=1)
    pool.acquire()
    pool.release()
    assert pool.free == 1


def test_thread_joined_properly():
    out = []
    t = threading.Thread(target=lambda: out.append(1))
    t.start()
    t.join(timeout=5)
    assert out == [1]
