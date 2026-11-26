import socket
import sqlite3
import time
from pathlib import Path

REPORT = Path("/tmp/zoo_export.txt")  # bug: fixed shared path instead of tmp_path


def test_export_report_a():
    try:
        with REPORT.open("a") as fh:
            fh.write("A\n")
        time.sleep(1.5)
        assert REPORT.read_text() == "A\n"  # someone else wrote into "our" report
    finally:
        REPORT.unlink(missing_ok=True)


def test_bind_metrics_port_a():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 47011))  # bug: fixed port
        time.sleep(1.5)
    finally:
        s.close()


def test_create_schema_a():
    db = sqlite3.connect("/tmp/zoo.db")  # bug: shared database file
    try:
        db.execute("CREATE TABLE users (id INTEGER)")
        time.sleep(1.5)
        db.execute("DROP TABLE users")
    finally:
        db.close()
