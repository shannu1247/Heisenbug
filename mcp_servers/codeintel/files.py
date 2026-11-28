"""Bounded reads, search, the file tree and per-path git history. All confined to the repo."""

from __future__ import annotations

import fnmatch
import re
import subprocess

from .repo import Repo, RepoError, numbered

MAX_READ_LINES = 200
MAX_MATCHES = 50
MAX_TREE = 400


def read_source(repo: Repo, path: str, start: int = 1, end: int | None = None) -> dict:
    lines = repo.read(path).splitlines()
    start = max(1, start)
    end = min(len(lines), end if end else start + MAX_READ_LINES - 1, start + MAX_READ_LINES - 1)
    if start > len(lines):
        raise RepoError(f"{path} has only {len(lines)} lines")
    return {"path": path, "start": start, "end": end, "total_lines": len(lines),
            "text": numbered("\n".join(lines[start - 1:end]), start)}


def search_code(repo: Repo, pattern: str, glob: str | None = None) -> dict:
    try:
        rx = re.compile(pattern)
    except re.error as e:
        raise RepoError(f"invalid regex: {e}") from e
    matches, files = [], 0
    for p in repo.files():
        rel = repo.rel(p)
        if glob and not fnmatch.fnmatch(rel, glob):
            continue
        if p.suffix in (".pyc", ".db", ".png", ".jpg", ".zip", ".whl") or p.stat().st_size > 500_000:
            continue
        files += 1
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                matches.append({"file": rel, "line": i, "text": line.strip()[:200]})
                if len(matches) > MAX_MATCHES:
                    return {"matches": matches[:MAX_MATCHES], "truncated": True,
                            "files_searched": files}
    return {"matches": matches, "truncated": False, "files_searched": files}


def tree(repo: Repo) -> list[str]:
    out = [repo.rel(p) for p in repo.files()]
    return out[:MAX_TREE] + ([f"... {len(out) - MAX_TREE} more"] if len(out) > MAX_TREE else [])


def log_for_path(repo: Repo, path: str, limit: int = 10) -> dict:
    """Commits that touched `path` (the reference git server's git_log cannot filter by path)."""
    repo.resolve(path)  # confinement check, even though git would also refuse
    limit = max(1, min(limit, 50))
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo.root), "log", f"-n{limit}", "--follow", "--date=short",
             "--format=%h%x1f%ad%x1f%an%x1f%s", "--", path],
            check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RepoError(f"git is not available: {e}") from e
    if proc.returncode != 0:
        raise RepoError(f"git log failed: {proc.stderr.strip()[:300]}")
    commits = []
    for line in proc.stdout.splitlines():
        sha, date, author, subject = (line.split("\x1f") + ["", "", ""])[:4]
        commits.append({"commit": sha, "date": date, "author": author, "subject": subject})
    return {"path": path, "commits": commits,
            "note": "" if commits else "No commits touch this path (new or untracked file)."}
