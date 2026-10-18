"""apply_patch — the Codex multi-file patch format, applied atomically.

    *** Begin Patch
    *** Add File: path/new.py
    +line one
    +line two
    *** Update File: path/old.py
    *** Move to: path/renamed.py        (optional)
    @@ def some_function                (optional anchor: a line to search after)
     context line
    -removed line
    +added line
    *** Delete File: path/gone.py
    *** End Patch

Each Update hunk is located by its old block (context + removed lines) —
exact first, then ignoring trailing whitespace, then ignoring all
surrounding whitespace. A hunk must match exactly one place (after its @@
anchor, if given). Everything is computed before anything is written: one
failing hunk leaves every file untouched.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

BEGIN, END = "*** Begin Patch", "*** End Patch"
ADD, UPDATE, DELETE, MOVE = "*** Add File: ", "*** Update File: ", "*** Delete File: ", "*** Move to: "
EOF_MARK = "*** End of File"


class PatchError(ValueError):
    pass


def _strs() -> list[str]:
    return []


def _hunks() -> list["Hunk"]:
    return []


def _same(s: str) -> str:
    return s


@dataclass
class Hunk:
    anchor: str = ""
    lines: list[str] = field(default_factory=_strs)  # each starts with ' ', '-' or '+'

    @property
    def old(self) -> list[str]:
        return [ln[1:] for ln in self.lines if ln[:1] in (" ", "-")]

    @property
    def new(self) -> list[str]:
        return [ln[1:] for ln in self.lines if ln[:1] in (" ", "+")]


@dataclass
class FileOp:
    kind: str            # add | update | delete
    path: str
    move_to: str = ""
    add_lines: list[str] = field(default_factory=_strs)
    hunks: list[Hunk] = field(default_factory=_hunks)


def parse_patch(text: str) -> list[FileOp]:
    lines = text.replace("\r\n", "\n").split("\n")
    # tolerate surrounding whitespace / a heredoc wrapper
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines or lines[0].strip() != BEGIN:
        raise PatchError(f"patch must start with '{BEGIN}'")
    if lines[-1].strip() != END:
        raise PatchError(f"patch must end with '{END}'")
    ops: list[FileOp] = []
    cur: FileOp | None = None
    hunk: Hunk | None = None
    for raw in lines[1:-1]:
        if raw.startswith(ADD):
            cur = FileOp("add", raw[len(ADD):].strip())
            ops.append(cur)
            hunk = None
        elif raw.startswith(UPDATE):
            cur = FileOp("update", raw[len(UPDATE):].strip())
            ops.append(cur)
            hunk = None
        elif raw.startswith(DELETE):
            cur = FileOp("delete", raw[len(DELETE):].strip())
            ops.append(cur)
            hunk = None
        elif raw.startswith(MOVE):
            if cur is None or cur.kind != "update":
                raise PatchError("'*** Move to:' must follow '*** Update File:'")
            cur.move_to = raw[len(MOVE):].strip()
        elif cur is None:
            if raw.strip():
                raise PatchError(f"unexpected line before any file header: {raw[:80]!r}")
        elif cur.kind == "add":
            if not raw.startswith("+"):
                raise PatchError(f"Add File lines must start with '+': {raw[:80]!r}")
            cur.add_lines.append(raw[1:])
        elif cur.kind == "delete":
            if raw.strip():
                raise PatchError("Delete File takes no body")
        else:  # update
            if raw.startswith("@@"):
                hunk = Hunk(anchor=raw[2:].strip())
                cur.hunks.append(hunk)
            elif raw.strip() == EOF_MARK:
                continue
            elif raw[:1] in (" ", "-", "+") or raw == "":
                if hunk is None:
                    hunk = Hunk()
                    cur.hunks.append(hunk)
                hunk.lines.append(raw if raw else " ")
            else:
                raise PatchError(f"hunk lines must start with ' ', '-' or '+': {raw[:80]!r}")
    for op in ops:
        if not op.path:
            raise PatchError(f"{op.kind} needs a path")
        if op.kind == "update" and not op.hunks and not op.move_to:
            raise PatchError(f"Update File {op.path} has no hunks")
        for h in op.hunks:
            if not any(ln[:1] in ("-", "+") for ln in h.lines):
                raise PatchError(f"a hunk in {op.path} changes nothing")
    if not ops:
        raise PatchError("patch contains no file operations")
    return ops


def _find(lines: list[str], block: list[str], start: int) -> list[int]:
    """Indices where ``block`` occurs in ``lines`` at or after ``start`` —
    exact, then trailing-whitespace-insensitive, then fully stripped."""
    if not block:
        return [len(lines)] if start <= len(lines) else []
    norms: tuple[Callable[[str], str], ...] = (_same, str.rstrip, str.strip)
    for norm in norms:
        want = [norm(b) for b in block]
        hits = [i for i in range(start, len(lines) - len(block) + 1)
                if [norm(x) for x in lines[i:i + len(block)]] == want]
        if hits:
            return hits
    return []


def apply_hunks(text: str, hunks: list[Hunk], path: str) -> str:
    trailing_nl = text.endswith("\n")
    lines = text.split("\n")
    if trailing_nl:
        lines = lines[:-1]
    cursor = 0
    for n, h in enumerate(hunks, 1):
        start = cursor
        if h.anchor:
            anchor_hits = [i for i in range(cursor, len(lines))
                           if lines[i].strip() == h.anchor.strip()
                           or h.anchor.strip() in lines[i]]
            if not anchor_hits:
                raise PatchError(f"{path}: hunk {n} anchor '@@ {h.anchor}' not found")
            start = anchor_hits[0]
        old = h.old
        hits = _find(lines, old, start)
        if not hits:
            preview = "\n".join(old[:6])
            raise PatchError(f"{path}: hunk {n} did not match the file — re-read it "
                             f"and copy the context lines exactly:\n{preview}")
        if len(hits) > 1:
            raise PatchError(f"{path}: hunk {n} matches {len(hits)} places — add more "
                             "context lines or an '@@ <line>' anchor to make it unique")
        i = hits[0]
        # Context lines keep the FILE's text (a whitespace-tolerant match
        # must not rewrite them); only '-' lines go and '+' lines arrive.
        original = lines[i:i + len(old)]
        replacement: list[str] = []
        k = 0
        for ln in h.lines:
            tag, body = ln[:1], ln[1:]
            if tag == " ":
                replacement.append(original[k])
                k += 1
            elif tag == "-":
                k += 1
            else:
                replacement.append(body)
        lines[i:i + len(old)] = replacement
        cursor = i + len(replacement)
    out = "\n".join(lines)
    return out + "\n" if (trailing_nl or not text) and lines else out


@dataclass
class PatchResult:
    writes: dict[Path, str]          # final content per path
    deletes: list[Path]
    summary: list[str]


def plan_patch(text: str, resolve: Callable[[str], Path],
               read: Callable[[Path], str]) -> PatchResult:
    """Compute every file's new content without writing anything."""
    ops = parse_patch(text)
    writes: dict[Path, str] = {}
    deletes: list[Path] = []
    summary: list[str] = []
    for op in ops:
        p = resolve(op.path)
        if op.kind == "add":
            if p.exists() and p not in deletes:
                raise PatchError(f"Add File {op.path}: already exists (use Update File)")
            body = "\n".join(op.add_lines)
            writes[p] = body + ("\n" if op.add_lines else "")
            summary.append(f"A {op.path}")
        elif op.kind == "delete":
            if not p.is_file():
                raise PatchError(f"Delete File {op.path}: no such file")
            deletes.append(p)
            summary.append(f"D {op.path}")
        else:
            base = writes.get(p)
            if base is None:
                if not p.is_file():
                    raise PatchError(f"Update File {op.path}: no such file")
                base = read(p)
            new = apply_hunks(base, op.hunks, op.path) if op.hunks else base
            if op.move_to:
                dest = resolve(op.move_to)
                if dest.exists():
                    raise PatchError(f"Move to {op.move_to}: destination exists")
                writes[dest] = new
                deletes.append(p)
                writes.pop(p, None)
                summary.append(f"R {op.path} -> {op.move_to}")
            else:
                writes[p] = new
                summary.append(f"M {op.path}")
    return PatchResult(writes=writes, deletes=deletes, summary=summary)
