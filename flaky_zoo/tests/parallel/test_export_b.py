import socket
import sqlite3
import time
from pathlib import Path

REPORT = Path("/tmp/zoo_export.txt")


def test_export_report_b():
    try:
        with REPORT.open("a") as fh:
            fh.write("B\n")
        time.sleep(1.5)
        assert REPORT.read_text() == "B\n"
    finally:
        REPORT.unlink(missing_ok=True)


def test_bind_metrics_port_b():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 47011))
        time.sleep(1.5)
    finally:
        s.close()


def test_create_schema_b():
    db = sqlite3.connect("/tmp/zoo.db")
    try:
        db.execute("CREATE TABLE users (id INTEGER)")
        time.sleep(1.5)
        db.execute("DROP TABLE users")
    finally:
        db.close()
