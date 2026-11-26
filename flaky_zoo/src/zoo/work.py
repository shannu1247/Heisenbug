"""CPU work and timing-sensitive helpers."""
import hashlib
import time

_DATA = b"x" * 40_000_000


def busy(n: int = 2_000_000) -> int:
    """About 40 ms of pure-Python CPU work on a fast laptop (holds the GIL)."""
    return sum(range(n))


def hash_job() -> str:
    """About 30 ms of work in C that RELEASES the GIL (like real I/O or native code)."""
    return hashlib.sha256(_DATA).hexdigest()


class TTLCache:
    def __init__(self, ttl: float) -> None:
        self.ttl = ttl
        self._data: dict[str, tuple[float, str]] = {}

    def set(self, key: str, value: str) -> None:
        self._data[key] = (time.monotonic(), value)

    def get(self, key: str) -> str | None:
        item = self._data.get(key)
        if item is None or time.monotonic() - item[0] > self.ttl:
            return None
        return item[1]
