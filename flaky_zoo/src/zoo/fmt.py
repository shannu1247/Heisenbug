"""Formatting that silently depends on the machine's timezone or terminal."""
import shutil
import time
from datetime import datetime


def format_epoch(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))  # local time, not UTC


def day_label(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")  # local time, not UTC


def banner(title: str = "ZOO") -> str:
    width = shutil.get_terminal_size().columns  # reads COLUMNS when there is no terminal
    return title.center(width, "=")
