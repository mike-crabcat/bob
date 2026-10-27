"""A coder run's durable state — everything needed to resume after a restart.

Lives in ``<workspace>/coder/<short_id>/``:

- ``state.json``       this dataclass (plan, budgets, inbox, pending ask, …)
- ``transcript.json``  the live run_turn message list (the conversation)
- ``PLAN.md`` / ``NOTES.md``  human-readable plan and compaction notes
- ``.undo/<rel>``      the original of every file the run touched
- ``changes.diff``     the combined diff, written at finish
"""

from __future__ import annotations

import difflib
import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

STATE_FILE = "state.json"
TRANSCRIPT_FILE = "transcript.json"


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _plan() -> list[dict[str, str]]:
    return []


def _floats() -> dict[str, float]:
    return {}


def _bools() -> dict[str, bool]:
    return {}


def _strs() -> list[str]:
    return []


@dataclass
class CoderState:
    subagent_id: str
    task: str
    parent_session_key: str
    session_key: str
    workspace: str
    signoff: str = "none"               # none | plan | plan+irreversible
    status: str = "running"             # running | parked | finished | failed
    plan: list[dict[str, str]] = field(default_factory=_plan)
    read_mtimes: dict[str, float] = field(default_factory=_floats)   # rel -> mtime
    touched: dict[str, bool] = field(default_factory=_bools)        # rel -> existed before
    inbox: list[str] = field(default_factory=_strs)   # legacy; see push_inbox
    pending_question: dict[str, Any] | None = None
    questions_asked: int = 0
    plan_approved: bool = False
    # Existing skills Bob approved this run to delete/overwrite files in
    # (tools._skill_block). 2026-10-25: a stale build goal's coder deleted a
    # live game's daemon as "stale artifacts".
    skill_unlocks: list[str] = field(default_factory=_strs)
    skill_lock_pending: str | None = None
    finished: dict[str, Any] | None = None
    iterations: int = 0
    segments: int = 0
    compactions: int = 0
    started_at: float = field(default_factory=time.time)
    elapsed_s: float = 0.0
    no_finish_nudges: int = 0

    # ------------------------------------------------------------ paths
    @property
    def short(self) -> str:
        return self.subagent_id[:8]

    @property
    def task_dir(self) -> Path:
        return Path(self.workspace) / "coder" / self.short

    @property
    def task_dir_rel(self) -> str:
        return f"coder/{self.short}"

    # ------------------------------------------------------- persistence
    def save(self) -> None:
        _write_atomic(self.task_dir / STATE_FILE, json.dumps(asdict(self), indent=1))
        self._write_plan_md()

    def save_transcript(self, messages: list[dict[str, Any]]) -> None:
        _write_atomic(self.task_dir / TRANSCRIPT_FILE,
                      json.dumps(messages, default=str))

    def load_transcript(self) -> list[dict[str, Any]]:
        p = self.task_dir / TRANSCRIPT_FILE
        if not p.is_file():
            return []
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []
        return data if isinstance(data, list) else []

    @classmethod
    def load(cls, workspace: Path, subagent_id: str) -> "CoderState | None":
        p = Path(workspace) / "coder" / subagent_id[:8] / STATE_FILE
        if not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})

    def _write_plan_md(self) -> None:
        if not self.plan:
            return
        marks = {"done": "[x]", "in_progress": "[~]", "pending": "[ ]"}
        body = "\n".join(f"- {marks.get(s.get('status', 'pending'), '[ ]')} {s.get('step', '')}"
                         for s in self.plan)
        _write_atomic(self.task_dir / "PLAN.md", f"# Plan\n\n{body}\n")

    # --------------------------------------------------------- inbox
    # Bob's messages to a LIVE run. Kept out of state.json on purpose: the
    # running loop saves its in-memory state after every tool round and
    # would clobber a message appended by deliver() in between (found by
    # test, 2026-10-18). Append-only file; drained at the next boundary.
    @property
    def inbox_path(self) -> Path:
        return self.task_dir / "inbox.jsonl"

    def push_inbox(self, message: str) -> None:
        self.task_dir.mkdir(parents=True, exist_ok=True)
        with open(self.inbox_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"message": message}) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def drain_inbox(self) -> list[str]:
        p = self.inbox_path
        if not p.is_file():
            return []
        claimed = p.with_suffix(f".draining.{os.getpid()}")
        try:
            os.replace(p, claimed)       # atomic claim; new pushes start a fresh file
        except FileNotFoundError:
            return []
        out: list[str] = []
        for line in claimed.read_text(encoding="utf-8").splitlines():
            try:
                out.append(str(json.loads(line)["message"]))
            except (json.JSONDecodeError, KeyError, TypeError):
                continue
        claimed.unlink(missing_ok=True)
        return out

    # ---------------------------------------------------- undo / diff
    def snapshot_before_write(self, rel: str, abs_path: Path) -> None:
        """Keep the original of a file the first time this run touches it."""
        if rel in self.touched:
            return
        existed = abs_path.is_file()
        self.touched[rel] = existed
        if existed:
            dest = self.task_dir / ".undo" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(abs_path.read_bytes())

    def combined_diff(self, *, max_chars: int = 200_000) -> str:
        out: list[str] = []
        ws = Path(self.workspace)
        for rel, existed in sorted(self.touched.items()):
            before = ""
            if existed:
                try:
                    before = (self.task_dir / ".undo" / rel).read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    out.append(f"Binary or unreadable original: {rel}\n")
                    continue
            cur = ws / rel
            after = ""
            if cur.is_file():
                try:
                    after = cur.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    out.append(f"Binary file changed: {rel}\n")
                    continue
            if before == after:
                continue
            out.extend(difflib.unified_diff(
                before.splitlines(keepends=True), after.splitlines(keepends=True),
                fromfile=f"a/{rel}" if existed else "/dev/null",
                tofile=f"b/{rel}" if cur.is_file() else "/dev/null", n=3))
        text = "".join(out)
        return text if len(text) <= max_chars else text[:max_chars] + "\n… [diff truncated]\n"

    def undo_all(self) -> list[str]:
        """Restore every touched file to its original; delete created ones."""
        ws = Path(self.workspace)
        restored: list[str] = []
        for rel, existed in self.touched.items():
            cur = ws / rel
            if existed:
                src = self.task_dir / ".undo" / rel
                if src.is_file():
                    cur.parent.mkdir(parents=True, exist_ok=True)
                    cur.write_bytes(src.read_bytes())
                    restored.append(f"restored {rel}")
            elif cur.is_file():
                cur.unlink()
                restored.append(f"deleted {rel}")
        self.touched = {}
        self.read_mtimes = {}
        return restored
