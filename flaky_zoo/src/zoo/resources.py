"""Resources that are taken and never given back (leaks)."""


class PoolExhausted(RuntimeError):
    pass


class Pool:
    def __init__(self, size: int) -> None:
        self.free = size

    def acquire(self) -> int:
        if self.free == 0:
            raise PoolExhausted("no free connections")
        self.free -= 1
        return self.free

    def release(self) -> None:
        self.free += 1


POOL = Pool(size=3)
OPEN_HANDLES: list = []
LISTENERS: list = []


def open_audit_log(path):
    fh = open(path, "a", encoding="utf-8")  # bug: never closed
    OPEN_HANDLES.append(fh)
    return fh


def on_event(callback) -> None:
    LISTENERS.append(callback)  # bug: never removed
