"""CI history: JUnit XML in, per-test statistics out. Stored in SQLite (`ci_runs` table).

A test is FLAKY in CI if it both passed and failed on the same code; it is BROKEN if it
(almost) always fails. Rates come with a 95% Wilson interval, because 2 failures out of 3
runs and 200 out of 300 are not the same evidence.
"""

from __future__ import annotations

import hashlib
import sqlite3
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from heisenbug.stats.decisions import wilson_interval

from mcp_servers.testlab.fingerprint import fingerprint

SCHEMA = """
CREATE TABLE IF NOT EXISTS ci_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nodeid TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('passed', 'failed', 'error', 'skipped')),
    duration_s REAL NOT NULL DEFAULT 0,
    fingerprint TEXT,
    message TEXT,
    "commit" TEXT,
    run_at TEXT NOT NULL,
    source_file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ci_runs_nodeid ON ci_runs (nodeid, run_at);
CREATE TABLE IF NOT EXISTS ci_ingests (
    sha256 TEXT PRIMARY KEY, source_file TEXT NOT NULL, ingested_at TEXT NOT NULL, rows INTEGER
);
"""


class CIError(ValueError):
    pass


@dataclass
class CaseRow:
    nodeid: str
    outcome: str
    duration_s: float
    message: str | None


def junit_nodeid(classname: str, name: str, file: str | None = None) -> str:
    """pytest JUnit 'tests.order.test_a' + 'test_x' -> 'tests/order/test_a.py::test_x'."""
    parts = [p for p in classname.split(".") if p]
    classes: list[str] = []
    while parts and parts[-1][:1].isupper():  # TestSomething classes come last
        classes.insert(0, parts.pop())
    path = file.replace("\\", "/") if file else "/".join(parts) + ".py"
    return "::".join([path, *classes, name])


def parse_junit(xml_text: str) -> tuple[list[CaseRow], str | None]:
    """Returns the test cases and the suite timestamp (if any)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise CIError(f"not valid JUnit XML: {e}") from e
    suites = [root] if root.tag == "testsuite" else root.findall(".//testsuite")
    stamp = next((s.get("timestamp") for s in suites if s.get("timestamp")), None)
    rows: list[CaseRow] = []
    for case in root.iter("testcase"):
        nodeid = junit_nodeid(case.get("classname", ""), case.get("name", "?"), case.get("file"))
        outcome, message = "passed", None
        for tag in ("failure", "error", "skipped"):
            el = case.find(tag)
            if el is not None:
                outcome = {"failure": "failed", "error": "error", "skipped": "skipped"}[tag]
                message = (el.get("message") or (el.text or "")).strip()[:2000] or None
                break
        rows.append(CaseRow(nodeid, outcome, float(case.get("time") or 0), message))
    if not rows:
        raise CIError("no <testcase> elements found")
    return rows, stamp


class CIStore:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    # ---- write ----
    def ingest_junit(self, path: Path, commit: str | None = None) -> dict:
        if not path.is_file():
            raise CIError(f"file not found: {path}")
        raw = path.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        rows, stamp = parse_junit(raw.decode("utf-8", errors="replace"))
        run_at = stamp or datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
        with self._conn() as c:
            if c.execute("SELECT 1 FROM ci_ingests WHERE sha256 = ?", (sha,)).fetchone():
                return {"source_file": path.name, "rows": 0, "already_ingested": True}
            c.executemany(
                'INSERT INTO ci_runs (nodeid, outcome, duration_s, fingerprint, message, "commit",'
                " run_at, source_file) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [(r.nodeid, r.outcome, r.duration_s,
                  fingerprint(r.message, r.nodeid.split("::")[0]) if r.message and
                  r.outcome in ("failed", "error") else None,
                  r.message, commit, run_at, path.name) for r in rows])
            c.execute("INSERT INTO ci_ingests VALUES (?, ?, ?, ?)",
                      (sha, path.name, datetime.now(UTC).isoformat(), len(rows)))
        counts = Counter(r.outcome for r in rows)
        return {"source_file": path.name, "rows": len(rows), "already_ingested": False,
                "run_at": run_at, "outcomes": dict(counts)}

    # ---- read ----
    def history(self, nodeid: str, limit: int = 20) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                'SELECT outcome, duration_s, fingerprint, message, "commit", run_at, source_file '
                "FROM ci_runs WHERE nodeid = ? ORDER BY run_at DESC, id DESC LIMIT ?",
                (nodeid, max(1, min(limit, 200)))).fetchall()
        return [dict(r) for r in rows]

    def flake_stats(self, nodeid: str) -> dict:
        with self._conn() as c:
            rows = c.execute(
                "SELECT outcome, duration_s, fingerprint, message, run_at FROM ci_runs "
                "WHERE nodeid = ? ORDER BY run_at, id", (nodeid,)).fetchall()
        if not rows:
            return {"nodeid": nodeid, "known": False, "runs": 0,
                    "note": "No CI history for this test."}
        counted = [r for r in rows if r["outcome"] in ("passed", "failed", "error")]
        fails = [r for r in counted if r["outcome"] != "passed"]
        n, k = len(counted), len(fails)
        lo, hi = wilson_interval(k, n)
        fps = Counter(r["fingerprint"] for r in fails if r["fingerprint"])
        examples = {}
        for r in fails:
            if r["fingerprint"] and r["fingerprint"] not in examples:
                examples[r["fingerprint"]] = (r["message"] or "")[:300]
        first_flaky = None
        seen_pass = False
        for r in counted:
            if r["outcome"] == "passed":
                seen_pass = True
            elif seen_pass:
                first_flaky = r["run_at"]
                break
        verdict = "no_failures" if k == 0 else "broken" if n >= 5 and k / n >= 0.95 else \
            "flaky" if k < n else "failing"
        return {"nodeid": nodeid, "known": True, "runs": n, "failures": k,
                "skipped": len(rows) - n, "failure_rate": round(k / n, 4) if n else 0.0,
                "wilson_95": [round(lo, 4), round(hi, 4)], "verdict": verdict,
                "fingerprints": [{"fingerprint": f, "count": c, "example": examples.get(f, "")}
                                 for f, c in fps.most_common(5)],
                "first_seen_flaky": first_flaky, "last_run": rows[-1]["run_at"],
                "mean_duration_s": round(sum(r["duration_s"] for r in counted) / n, 3) if n else 0}

    def rank_flaky(self, limit: int = 10) -> list[dict]:
        """Flaky tests (both passes and failures), ranked by flake rate x mean duration:
        roughly the CI time lost to reruns per run."""
        with self._conn() as c:
            rows = c.execute("""
                SELECT nodeid,
                       SUM(outcome IN ('failed','error')) AS failures,
                       SUM(outcome IN ('passed','failed','error')) AS runs,
                       AVG(duration_s) AS mean_s
                FROM ci_runs GROUP BY nodeid
                HAVING failures > 0 AND failures < runs""").fetchall()
        out = []
        for r in rows:
            rate = r["failures"] / r["runs"]
            out.append({"nodeid": r["nodeid"], "failures": r["failures"], "runs": r["runs"],
                        "failure_rate": round(rate, 4), "mean_duration_s": round(r["mean_s"], 3),
                        "score": round(rate * max(r["mean_s"], 0.001), 6)})
        out.sort(key=lambda x: (-x["score"], -x["failure_rate"], x["nodeid"]))
        return out[: max(1, min(limit, 100))]
