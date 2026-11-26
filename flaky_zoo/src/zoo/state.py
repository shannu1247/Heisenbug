"""Global state that tests can accidentally share (order pollution)."""
import os

CACHE: dict[str, str] = {}
SETTINGS = {"debug": False}
REGISTRY: list[str] = []


def login(user: str) -> None:
    CACHE["user"] = user


def register_plugin(name: str) -> None:
    REGISTRY.append(name)


class Counter:
    instances = 0  # class attribute shared by every test

    def __init__(self) -> None:
        Counter.instances += 1


def current_mode() -> str:
    return os.environ.get("ZOO_MODE", "dev")


def app_env() -> str:
    return os.environ.get("ZOO_ENV", "dev")
