"""The coder's toolset (docs/coder-plan.md → Tools).

Reuses Bob's workspace tools (read_file, edit_file, multi_edit, bash,
read_image, use_skill, sleep) behind a stale-edit guard and an undo
snapshot, and adds what Codex/Copilot-class agents expect: apply_patch,
write_file, structured grep/glob, a plan tool, and the integration tools
(report_progress, ask_bob, finish).
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

from server.context import AppContext
from server.services.coder.patch import plan_patch
from server.services.coder.state import CoderState
from server.services.tools import Tool, tool

MAX_QUESTIONS = 4
GREP_MAX = 200
GLOB_MAX = 300
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".undo"}
ASK_KINDS = ("clarify", "plan_signoff", "approval")
# Shell commands that delete or move files; checked against skills/<name>.
_DESTRUCTIVE_RE = re.compile(
    r"(?:^|[\s;&|(])(?:rm|rmdir|mv|unlink|shred|truncate)\s|\s-delete\b|"
    r"rsync\s[^\n]*--delete|git\s+(?:clean|checkout|restore|rm)\b|>\s*skills/")
_SKILL_PATH_RE = re.compile(r"(?:^|[\s'\"=/(])skills/([A-Za-z0-9_.-]+)")


def _rel(ws: Path, p: Path) -> str:
    return str(p.relative_to(ws))


def make_coder_tools(ctx: AppContext, state: CoderState, *,
                     on_progress: Callable[[str], Any] | None = None) -> list[Tool]:
    from server.services import file_tools as ft
    from server.services.workspace_tools import (
        _resolve_path, make_workspace_tools, resolve_writable)

    ws = Path(state.workspace).resolve()
    base = {t.name: t for t in ft.make_file_tools(ctx)}
    wst = {t.name: t for t in make_workspace_tools(ctx)}

    def _mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return -1.0

    def _note_read(p: Path) -> None:
        state.read_mtimes[_rel(ws, p)] = _mtime(p)

    def _stale(p: Path, *, require_read: bool) -> str | None:
        """Refuse edits to a file changed since this run last saw it (Bob
        or another worker may share the workspace), and — for str_replace
        style edits — edits to files this run never read."""
        rel = _rel(ws, p)
        if not p.is_file():
            return None
        seen = state.read_mtimes.get(rel)
        if seen is None:
            if require_read:
                return (f"Error: read {rel} with read_file before editing it "
                        "(edits need the file's exact current text)")
            return None
        if abs(_mtime(p) - seen) > 1e-6:
            return (f"Error: {rel} changed since you last read it (someone else "
                    "edited it). Re-read it with read_file, then redo the edit.")
        return None

    def _signoff_block(p: Path) -> str | None:
        if state.signoff == "none" or state.plan_approved:
            return None
        try:
            p.relative_to(state.task_dir.resolve())
            return None   # notes/scratch inside the task dir are always fine
        except ValueError:
            pass
        return ("Error: this task needs your plan signed off before you change "
                "files — write the plan with update_plan, then call "
                "ask_bob(question=<the plan>, kind='plan_signoff') and wait.")

    skills_root = ws / "skills"

    def _skill_of(p: Path) -> str | None:
        try:
            parts = p.resolve().relative_to(skills_root).parts
        except ValueError:
            return None
        return parts[0] if len(parts) >= 2 else None

    def _skill_block(p: Path, action: str) -> str | None:
        """Deleting, overwriting or moving a file that already existed in
        someone's skill needs Bob's approval for that skill. Edits and new
        files are free. A coder once 'reconciled stale artifacts' by deleting
        a live game's daemon (2026-10-25)."""
        skill = _skill_of(p)
        if skill is None or skill in state.skill_unlocks:
            return None
        if not p.is_file() or state.touched.get(_rel(ws, p)) is False:
            return None    # not there, or this run created it
        return _skill_refusal(skill, f"{action} {_rel(ws, p)}")

    def _skill_refusal(skill: str, what: str) -> str:
        files = [f for f in (skills_root / skill).rglob("*")
                 if f.is_file() and not any(part in _SKIP_DIRS for part in f.parts)]
        newest = max((_mtime(f) for f in files), default=0.0)
        age_h = (time.time() - newest) / 3600 if newest else 0.0
        sample = ", ".join(_rel(ws, f) for f in sorted(files, key=_mtime, reverse=True)[:6])
        state.skill_lock_pending = skill
        state.save()
        return (f"Error: refused to {what}. skills/{skill} is an existing skill ({len(files)} files, "
                f"last changed {age_h:.1f}h ago, e.g. {sample}). It may be live and in use: treat it "
                "as someone's working code, not stale debris, even if your brief names this path. "
                "Add or edit files alongside it instead. If you really must delete, overwrite or "
                f"move its files, call ask_bob(kind='approval') saying exactly which files in "
                f"skills/{skill} you'd remove or replace and why, and wait for his answer.")

    def _resolve_w(path: str) -> Path:
        return resolve_writable(ctx, path)

    def _after_write(p: Path) -> None:
        state.read_mtimes[_rel(ws, p)] = _mtime(p)

    # ------------------------------------------------------------ files
    @tool
    async def read_file(path: str, offset: int = 1, limit: int = ft.READ_DEFAULT_LIMIT) -> str:
        """Read a workspace text file with line numbers, a page at a time (header gives the total line count; pass offset to read further). Read a file before editing it — edits need its exact current text."""
        out = str(await base["read_file"].handler(path=path, offset=offset, limit=limit))
        try:
            p = _resolve_path(ctx, path)
            if p.is_file() and not str(out).startswith("Error"):
                _note_read(p)
        except ValueError:
            pass
        return out

    async def _guarded(path: str, inner: Callable[[], Any]) -> str:
        try:
            p = _resolve_w(path)
        except ValueError as e:
            return f"Error: {e}"
        for check in (_signoff_block(p), _stale(p, require_read=True)):
            if check:
                return check
        state.snapshot_before_write(_rel(ws, p), p)
        out = await inner()
        if not str(out).startswith("Error"):
            _after_write(p)
        state.save()
        return out

    @tool
    async def edit_file(path: str, old_string: str, new_string: str,
                        replace_all: bool = False) -> str:
        """Exact-text replacement in one file (str_replace): old_string must match exactly, whitespace included, and be unique — add surrounding lines if it repeats, or replace_all=true. Returns the diff. Prefer apply_patch for multi-hunk or multi-file changes."""
        return await _guarded(path, lambda: base["edit_file"].handler(
            path=path, old_string=old_string, new_string=new_string, replace_all=replace_all))

    @tool
    async def multi_edit(path: str, edits: list[dict[str, Any]]) -> str:
        """Several exact-text replacements to ONE file, in order, all-or-nothing. Each edit is {"old_string", "new_string", "replace_all"?}. Returns one combined diff."""
        return await _guarded(path, lambda: base["multi_edit"].handler(path=path, edits=edits))

    @tool
    async def write_file(path: str, content: str) -> str:
        """Create a file, or overwrite one with complete new content (parent folders are created). For changing part of an existing file use apply_patch or edit_file instead."""
        try:
            p = _resolve_w(path)
        except ValueError as e:
            return f"Error: {e}"
        for check in (_signoff_block(p), _stale(p, require_read=False),
                      _skill_block(p, "overwrite")):
            if check:
                return check
        rel = _rel(ws, p)
        before = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else None
        state.snapshot_before_write(rel, p)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        _after_write(p)
        state.save()
        n = content.count("\n") + (0 if content.endswith("\n") or not content else 1)
        if before is None:
            return f"Created {rel} ({n} lines, {len(content)} chars)"
        return f"Overwrote {rel} ({n} lines)\n" + ft._diff(before, content, rel)  # pyright: ignore[reportPrivateUsage]

    @tool
    async def apply_patch(patch: str) -> str:
        """Apply a multi-file patch atomically (Codex format). All hunks across all files apply, or nothing is written.

*** Begin Patch
*** Add File: path/new.py
+every line of the new file, prefixed with +
*** Update File: path/existing.py
*** Move to: path/renamed.py   (optional)
@@ def anchor_line             (optional: search after this line)
 unchanged context line
-line to remove
+line to add
*** Delete File: path/old.py
*** End Patch

Give ~3 lines of context around each change so the hunk matches exactly one place. Paths are workspace-relative."""
        def _read(p: Path) -> str:
            return p.read_text(encoding="utf-8")
        try:
            planned = plan_patch(patch, _resolve_w, _read)
        except UnicodeDecodeError:
            return "Error: patch not applied — a target file is not UTF-8 text"
        except ValueError as e:   # PatchError and path refusals
            return f"Error: patch not applied — {e}"
        for p in list(planned.writes) + planned.deletes:
            for check in (_signoff_block(p), _stale(p, require_read=False)):
                if check:
                    return check.replace("Error:", "Error: patch not applied —", 1)
        for p in planned.deletes:
            if p not in planned.writes and (check := _skill_block(p, "delete")):
                return check.replace("Error:", "Error: patch not applied —", 1)
        for p in list(planned.writes) + planned.deletes:
            state.snapshot_before_write(_rel(ws, p), p)
        for p, text in planned.writes.items():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
            _after_write(p)
        for p in planned.deletes:
            if p.is_file() and p not in planned.writes:
                p.unlink()
                state.read_mtimes.pop(_rel(ws, p), None)
        state.save()
        return "Patch applied:\n" + "\n".join(planned.summary)

    # ----------------------------------------------------------- search
    @tool
    async def grep(pattern: str, path: str = ".", glob: str = "",
                   ignore_case: bool = False, max_results: int = 100) -> str:
        """Search file contents with ripgrep (regex). Returns path:line:text, capped. `glob` filters files (e.g. '*.py'). Faster and cheaper than grep/rg in bash."""
        try:
            root = _resolve_path(ctx, path)
        except ValueError as e:
            return f"Error: {e}"
        cmd = ["rg", "-n", "--no-heading", "--color", "never", "--max-columns", "300",
               "-g", "!.git", "-g", "!coder/*/.undo"]
        if ignore_case:
            cmd.append("-i")
        if glob:
            cmd += ["-g", glob]
        cmd += ["-e", pattern, str(root)]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=60)
        except asyncio.TimeoutError:
            proc.kill()
            return "Error: grep timed out after 60s — narrow the path or glob"
        if proc.returncode not in (0, 1):
            return f"Error: {err.decode(errors='replace').strip()[:300]}"
        lines = out.decode(errors="replace").splitlines()
        cap = max(1, min(max_results, GREP_MAX))
        shown = [ln.replace(str(ws) + os.sep, "", 1) for ln in lines[:cap]]
        if not shown:
            return "No matches."
        more = f"\n… {len(lines) - cap} more matches (narrow the search)" if len(lines) > cap else ""
        return "\n".join(shown) + more

    @tool
    async def glob(pattern: str, path: str = ".") -> str:
        """List files matching a glob pattern (e.g. '**/*.py', 'src/*.ts'), workspace-relative, newest first, capped."""
        try:
            root = _resolve_path(ctx, path)
        except ValueError as e:
            return f"Error: {e}"
        hits: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for fn in filenames:
                full = Path(dirpath) / fn
                rel = str(full.relative_to(root))
                if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(fn, pattern):
                    hits.append(full)
            if len(hits) > GLOB_MAX * 4:
                break
        hits.sort(key=lambda p: _mtime(p), reverse=True)
        if not hits:
            return "No files match."
        listed = [_rel(ws, p) for p in hits[:GLOB_MAX]]
        more = f"\n… {len(hits) - GLOB_MAX} more" if len(hits) > GLOB_MAX else ""
        return "\n".join(listed) + more

    # ------------------------------------------------------------- plan
    @tool
    async def update_plan(steps: list[Any]) -> str:
        """Set your plan: the full list of steps, each {"step": "...", "status": "pending"|"in_progress"|"done"} (a bare string means pending). Keep exactly one step in_progress while working. Call it at the start and whenever a step changes. Saved to PLAN.md in your task folder."""
        clean: list[dict[str, str]] = []
        for s in steps:
            if isinstance(s, str):          # models often send bare strings
                s = {"step": s, "status": "pending"}
            if not isinstance(s, dict) or not str(s.get("step") or "").strip():
                return "Error: each step needs a non-empty 'step'"
            st = str(s.get("status") or "pending").strip().lower()
            if st not in ("pending", "in_progress", "done"):
                return f"Error: status must be pending, in_progress or done (got {st!r})"
            clean.append({"step": str(s["step"]).strip()[:300], "status": st})
        state.plan = clean
        state.save()
        done = sum(1 for s in clean if s["status"] == "done")
        return f"Plan saved ({done}/{len(clean)} done)."

    # ------------------------------------------------------ integration
    @tool
    async def report_progress(text: str) -> str:
        """A one-line progress update for Bob (shows on his dashboard and in his view of your task). Use at real milestones, not every step. Does not pause you."""
        text = text.strip()[:400]
        if not text:
            return "Error: empty progress text"
        if on_progress is not None:
            res = on_progress(text)
            if asyncio.iscoroutine(res):
                await res
        return "Progress noted."

    @tool
    async def ask_bob(question: str, kind: str = "clarify") -> str:
        """Ask Bob (who spawned you) and PAUSE until he answers. kind: 'clarify' (the brief is ambiguous and the answer changes what you build), 'plan_signoff' (your task requires plan approval before changing files — put the plan in the question), 'approval' (before anything irreversible or paid: deleting user data, sending something external, spending money). Decide anything reversible yourself; don't ask about style or small choices. Bob can see who asked for this and what they said; you cannot. Your run pauses after this call — his answer arrives as your next message."""
        kind = (kind or "clarify").strip().lower()
        if kind not in ASK_KINDS:
            return f"Error: kind must be one of {', '.join(ASK_KINDS)}"
        if not question.strip():
            return "Error: empty question"
        if state.questions_asked >= MAX_QUESTIONS and kind == "clarify":
            return (f"Error: you've already asked {state.questions_asked} questions on "
                    "this task — decide this one yourself and note the assumption "
                    "in your final result.")
        state.pending_question = {"question": question.strip()[:3000], "kind": kind}
        if kind == "approval" and state.skill_lock_pending:
            state.pending_question["skill"] = state.skill_lock_pending
        state.questions_asked += 1
        state.status = "parked"
        state.save()
        return "Question sent to Bob. Your run pauses now; his answer will be your next message."

    @tool
    async def finish(result: str, artifacts: Any = None) -> str:
        """Finish the task. `result`: what you did and found — for Bob to relay, so lead with the outcome, then anything left undone or assumed. `artifacts`: workspace-relative paths of files the requester should get (images, PDFs, audio…). This ends your run."""
        arts: list[str] = []
        missing: list[str] = []
        # Models pass a bare path or a JSON-encoded list as often as a list.
        if isinstance(artifacts, str):
            raw = artifacts.strip()
            try:
                parsed = json.loads(raw) if raw.startswith("[") else None
            except json.JSONDecodeError:
                parsed = None
            artifacts = parsed if isinstance(parsed, list) else ([raw] if raw else [])
        for a in (artifacts or []):
            a = str(a)
            try:
                p = _resolve_path(ctx, a)
            except ValueError:
                missing.append(a)
                continue
            if p.is_file():
                arts.append(_rel(ws, p))
            else:
                missing.append(a)
        if missing:
            return f"Error: these artifacts don't exist: {', '.join(missing)} — fix the paths or drop them"
        if not result.strip():
            return "Error: result is empty"
        state.finished = {"result": result.strip(), "artifacts": arts}
        state.status = "finished"
        state.save()
        return "Finished."

    inner_bash = wst["bash"].handler

    @tool
    async def bash(command: str) -> str:
        """Run a shell command in the workspace sandbox (cwd = workspace root). stdout and stderr are both returned, followed by `[exit N]` — test runners often report on stderr. For anything slow (> a few minutes) background it: `nohup cmd > coder/<id>/x.log 2>&1 &` and check the log later. Paths must stay inside the workspace (no `..`)."""
        # stderr folded in and the exit code always shown: the plain bash
        # tool returns stdout only on success, so a passing unittest run
        # (which reports on stderr) came back blank (smoke test 2026-10-18).
        if _DESTRUCTIVE_RE.search(command):
            for skill in sorted(set(_SKILL_PATH_RE.findall(command))):
                if (skills_root / skill).is_dir() and skill not in state.skill_unlocks:
                    return _skill_refusal(skill, "run a delete/move command on")
        out = await inner_bash(command=f"{{ {command}\n}} 2>&1; printf '\n[exit %s]' \"$?\"")
        return str(out)

    keep = ("sleep", "read_image", "use_skill", "get_time")
    return [read_file, edit_file, multi_edit, write_file, apply_patch, grep, glob, bash,
            *[wst[n] for n in keep if n in wst],
            update_plan, report_progress, ask_bob, finish]

