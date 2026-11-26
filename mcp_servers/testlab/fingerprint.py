"""Failure fingerprints: a short ID that is the same for the same kind of failure.

Two failures "look the same" if they have the same exception type, the same message after
removing things that change every run (numbers, hex ids, temp paths), and the same file.
"""

from __future__ import annotations

import hashlib
import re

_RULES = [
    (re.compile(r"0x[0-9a-fA-F]+"), "0xH"),
    (re.compile(r"/tmp/[^\s'\"]+|/work/run\d+/"), "<tmp>/"),
    (re.compile(r"\b[0-9a-f]{16,}\b"), "<hex>"),
    (re.compile(r"\d+(\.\d+)?"), "N"),
    (re.compile(r"\s+"), " "),
]


def exception_type(message: str) -> str:
    head = message.split(":", 1)[0].strip()
    # "zoo.resources.PoolExhausted: ..." -> "PoolExhausted" (class names start with a capital)
    if re.fullmatch(r"[A-Za-z_][\w.]*", head) and head.rsplit(".", 1)[-1][:1].isupper():
        return head.rsplit(".", 1)[-1]
    if message.startswith("assert") or head == "AssertionError":
        return "AssertionError"
    return "Unknown"


def normalise(message: str) -> str:
    first_line = message.strip().splitlines()[0] if message.strip() else ""
    for pattern, repl in _RULES:
        first_line = pattern.sub(repl, first_line)
    return first_line[:300]


def fingerprint(message: str, path: str | None) -> str:
    file = (path or "").replace("\\", "/").rsplit("/", 1)[-1]
    key = f"{exception_type(message)}|{normalise(message)}|{file}"
    return hashlib.sha1(key.encode()).hexdigest()[:12]
