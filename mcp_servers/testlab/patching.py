"""A small, strict unified-diff applier (no git needed).

Strict means: every context line and removed line must match the file exactly.
If anything does not match, NOTHING is written (all-or-nothing).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class PatchError(ValueError):
    pass


@dataclass
class FilePatch:
    old_path: str | None  # None = new file
    new_path: str | None  # None = deleted file
    hunks: list[list[str]] = field(default_factory=list)  # lines starting with ' ', '-', '+'
    # 1-based old start line per hunk; None = a bare "@@" header (LLMs often omit the
    # numbers): the hunk is then placed by its context lines, which must match exactly once.
    starts: list[int | None] = field(default_factory=list)


def _clean(path: str) -> str | None:
    path = path.split("\t")[0].strip()
    if path == "/dev/null":
        return None
    if path[:2] in ("a/", "b/"):
        path = path[2:]
    if path.startswith("/") or ".." in path.split("/") or ":" in path or not path:
        raise PatchError(f"unsafe path in patch: {path!r}")
    return path


def parse(diff: str) -> list[FilePatch]:
    lines = diff.splitlines()
    files: list[FilePatch] = []
    i = 0
    while i < len(lines):
        if lines[i].startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            fp = FilePatch(_clean(lines[i][4:]), _clean(lines[i + 1][4:]))
            files.append(fp)
            i += 2
            continue
        m = HUNK.match(lines[i])
        if m or lines[i].startswith("@@"):
            if not files:
                raise PatchError("hunk before any file header")
            hunk: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].startswith(("@@", "--- ")):
                if lines[i].startswith("\\"):  # "\ No newline at end of file"
                    i += 1
                    continue
                line = lines[i] if lines[i] else " "  # some tools drop the space on blank lines
                if line[0] not in " +-":
                    raise PatchError(f"bad hunk line: {lines[i]!r}")
                hunk.append(line)
                i += 1
            files[-1].hunks.append(hunk)
            files[-1].starts.append(int(m.group(1)) if m else None)
            continue
        i += 1
    if not files or not any(f.hunks for f in files):
        raise PatchError("no file changes found in diff")
    return files


def _apply_hunks(original: list[str], fp: FilePatch) -> list[str]:
    out, pos = list(original), 0
    shift = 0
    for start, hunk in zip(fp.starts, fp.hunks, strict=True):
        old = [h[1:] for h in hunk if h[0] in " -"]
        new = [h[1:] for h in hunk if h[0] in " +"]
        if start is None:
            out, pos, shift = _place_by_context(out, pos, shift, old, new, fp)
            continue
        want = max(start - 1 + shift, 0)
        # exact position first, then search nearby (files may have moved a little)
        for offset in sorted(range(-50, 51), key=abs):
            at = want + offset
            if at >= pos and out[at:at + len(old)] == old:
                out[at:at + len(old)] = new
                shift += len(new) - len(old)
                pos = at + len(new)
                break
        else:
            raise PatchError(f"{fp.new_path or fp.old_path}: hunk at line {start} does not match")
    return out


def _place_by_context(out: list[str], pos: int, shift: int, old: list[str], new: list[str],
                      fp: FilePatch) -> tuple[list[str], int, int]:
    name = fp.new_path or fp.old_path
    if not old:  # pure addition without a line number: only safe into an empty/new file
        if out:
            raise PatchError(f"{name}: a hunk that only adds lines needs line numbers "
                             "(@@ -l,n +l,n @@) or context lines")
        return new, len(new), shift + len(new)
    hits = [at for at in range(pos, len(out) - len(old) + 1) if out[at:at + len(old)] == old]
    if len(hits) != 1:
        raise PatchError(f"{name}: hunk context matches {len(hits)} places (need exactly 1); "
                         "add line numbers or more context")
    at = hits[0]
    out = out[:at] + new + out[at + len(old):]
    return out, at + len(new), shift + len(new) - len(old)


def apply(root: Path, diff: str, *, reverse: bool = False, dry_run: bool = False) -> list[str]:
    """Apply `diff` under `root`. Returns the changed paths. All-or-nothing."""
    root = root.resolve()
    changes: dict[Path, str | None] = {}
    for fp in parse(diff):
        if reverse:
            fp = FilePatch(fp.new_path, fp.old_path,
                           [[("-" if h[0] == "+" else "+" if h[0] == "-" else " ") + h[1:]
                             for h in hunk] for hunk in fp.hunks], fp.starts)
        rel = fp.new_path or fp.old_path
        target = (root / rel).resolve()
        if root not in target.parents:
            raise PatchError(f"path escapes the repository: {rel}")
        if fp.old_path is None:
            if target.exists():
                raise PatchError(f"{rel}: file already exists")
            original = []
        elif not target.exists() and all(h[0] == "+" for hunk in fp.hunks for h in hunk):
            original = []  # "--- a/new.py" for a file that does not exist yet: a new file
        else:
            if not target.exists():
                raise PatchError(f"{rel}: file not found")
            original = target.read_text(encoding="utf-8").splitlines()
        result = _apply_hunks(original, fp)
        changes[target] = None if fp.new_path is None else "\n".join(result) + "\n"
    if not dry_run:
        for path, text in changes.items():
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
    return [str(p.relative_to(root)).replace("\\", "/") for p in changes]


def is_applied(root: Path, diff: str) -> bool:
    """True if the patch is already in the files (the reverse patch applies cleanly)."""
    try:
        apply(root, diff, reverse=True, dry_run=True)
        return True
    except PatchError:
        return False
