"""Runs INSIDE the sandbox container. Each test checks one safety rule of the box."""

import os
import socket
from pathlib import Path

import pytest


def test_not_root():
    assert os.getuid() != 0, "sandbox must not run as root"


def test_source_is_read_only():
    with pytest.raises(OSError):
        Path("/src/should_not_exist.txt").write_text("x")


def test_work_copy_is_writable():
    p = Path("/work/scratch.txt")
    p.write_text("ok")
    assert p.read_text() == "ok"


def test_no_network():
    with pytest.raises(OSError):
        socket.create_connection(("1.1.1.1", 53), timeout=3)


def test_time_machine_can_freeze_clock():
    import datetime as dt

    import time_machine

    with time_machine.travel(dt.datetime(2030, 1, 31, 23, 59, 59), tick=False):
        assert dt.datetime.now().year == 2030
