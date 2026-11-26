"""Code that uses randomness without letting tests control it."""
import random
import uuid


def make_code() -> str:
    return str(random.randint(0, 9999))  # bug: not zero-padded


def backoff_delay() -> float:
    return random.uniform(0.5, 1.1)


def pick_server() -> str:
    return random.choice(["eu-1", "eu-2", "us-1", "backup"])


def request_id() -> str:
    return uuid.uuid4().hex  # uses os.urandom: a random seed cannot control it


def dedupe(items: list[str]) -> list[str]:
    return list(set(items))  # bug: loses the original order
