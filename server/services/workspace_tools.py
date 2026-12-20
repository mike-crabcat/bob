"""Workspace tools for LLM function calling.

Usage:
    tools = make_workspace_tools(ctx)
    result = await dispatch.run_turn(messages, tools, ...)
"""

from __future__ import annotations


import asyncio
import contextvars
import base64
import json
import logging
import re
from pathlib import Path

from server.context import AppContext
from server.services.skill_env import build_skill_env
from server.services.tools import ImageInjection, VideoInjection, tool

logger = logging.getLogger(__name__)

_BASH_TIMEOUT_SECONDS = 900

# Foreground bash cap for the CURRENT turn, when tighter than the default.
# Set by DispatchRunner inside main conversational turns (whatsapp_incoming)
# — under backburner hold such a turn blocks its chat, so long commands
# belong in a goal room or run_bg_process. Routines, wakes and goal rooms
# never set it and keep the 900 s cap.
TURN_BASH_TIMEOUT: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "turn_bash_timeout", default=None)
_BASH_MAX_OUTPUT_CHARS = 30_000

# Native video is expensive to serve (base64 payload + per-second tokens) —
# one modest clip per turn, stills via read_image beyond that.
_VIDEO_MAX_BYTES = 20 * 1024 * 1024
_VIDEO_MIME = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".webm": "video/webm", ".mpeg": "video/mpeg", ".mpg": "video/mpeg",
}

# Sandbox guardrails. The bash tool is not chrooted — these checks catch the
# obvious escape vectors (direct DB clients, system paths, traversal). The
# system prompt carries the matching language. A determined agent can still
# evade regex filtering; stronger confinement (bubblewrap/seccomp) is the next
# layer if needed.

_DB_CLIENT_RE = re.compile(
    r"\b(sqlite3|psql|mysql|mariadb|duckdb|sqliteman|sqlitebrowser|dbeaver)\b",
    re.IGNORECASE,
)
_PRIVILEGE_RE = re.compile(r"(^|[\s;&|()`])(sudo|su|pkexec|doas)\b", re.IGNORECASE)
_DB_TOKEN_RE = re.compile(r"\b(bob\.db|bob_db_path)\b", re.IGNORECASE)
_TRAVERSAL_RE = re.compile(r"(^|[\s/\"'`=(])\.\.(?=[\s/\"'`)]|$)")
_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _strip_heredoc_bodies(command: str) -> str:
    """The command with heredoc BODIES removed (operators and delimiters
    kept). A body is data streamed to a command — file contents, code fed
    to an interpreter — not a path the shell resolves. 2026-10-08 eval
    finding: writing a TS file whose imports read '../lib/dates' was
    blocked as traversal, and models burned rounds evading the filter."""
    out: list[str] = []
    pending: list[tuple[str, bool]] = []          # (delimiter, strip_tabs)
    for line in command.split("\n"):
        if pending:
            delim, tabs = pending[0]
            if (line.lstrip("\t") if tabs else line) == delim:
                pending.pop(0)
                out.append(line)
            continue                               # body line: dropped
        out.append(line)
        for m in _HEREDOC_RE.finditer(line):
            pending.append((m.group(2), m.group(0).startswith("<<-")))
    return "\n".join(out)


# Commands whose leading argument is a program/pattern, not a path: its
# '..' is regex or code (sed 's|../lib|../src/lib|', awk '…', grep '../').
_SCRIPT_ARG_CMDS = {"sed", "awk", "gawk", "grep", "egrep", "fgrep", "rg"}
# Interpreters whose -c/-e/-pe value is code, not a path.
_CODE_FLAG_CMDS = {"python", "python3", "perl", "ruby", "node", "bash", "sh"}
_CODE_FLAGS = {"-c", "-e", "-pe", "-ne", "-E", "--eval"}
_SHELL_PUNCT = {";", "&&", "||", "|", "&", "(", ")", "|&"}
_PATH_DOTDOT_RE = re.compile(r"(^|[/=])\.\.(/|$)")


def _has_path_traversal(command: str) -> bool:
    """'..' used as a path component anywhere the shell would treat it as
    a path. Heredoc bodies, sed/awk/grep scripts and interpreter -c/-e code
    are data (2026-10-08 eval finding: import-fixing sed expressions and
    heredoc-written TS files were blocked). Unparseable quoting falls back
    to the strict regex."""
    import shlex
    text = _strip_heredoc_bodies(command)
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except ValueError:
        return bool(_TRAVERSAL_RE.search(text))
    cmd: str | None = None
    exempt_next = False
    script_taken = False
    for tok in tokens:
        if tok in _SHELL_PUNCT or set(tok) <= set(";&|()<>"):
            cmd, exempt_next, script_taken = None, False, False
            continue
        if exempt_next:
            exempt_next = False
            continue
        if cmd is None:
            if "=" in tok and not tok.startswith(("-", "/", ".")):
                if _PATH_DOTDOT_RE.search(tok.split("=", 1)[1]):
                    return True               # VAR=../x is still a path
                continue                       # env assignment prefix
            cmd = tok.rsplit("/", 1)[-1]
            if _PATH_DOTDOT_RE.search(tok):
                return True                    # ../bin/x as the command
            continue
        if cmd in _CODE_FLAG_CMDS and tok in _CODE_FLAGS:
            exempt_next = True
            continue
        if cmd in _SCRIPT_ARG_CMDS:
            if tok in ("-e", "--expression", "--regexp"):
                exempt_next = script_taken = True
                continue
            if not tok.startswith("-") and not script_taken:
                script_taken = True            # the script / pattern
                continue
        if _PATH_DOTDOT_RE.search(tok):
            return True
    return False
_SENSITIVE_PATH_RE = re.compile(
    r"(^|[\s\"'`=(])("
    r"/etc(?=[/\s\"'`)]|$)"
    r"|/root(?=[/\s\"'`)]|$)"
    r"|/var/lib(?=[/\s\"'`)]|$)"
    r"|/proc(?=[/\s\"'`)]|$)"
    r"|/sys(?=[/\s\"'`)]|$)"
    r"|/boot(?=[/\s\"'`)]|$)"
    r"|~/?\.ssh"
    r"|~/?\.aws"
    r"|~/?\.gnupg"
    r"|~/?\.config"
    r"|~/?\.env(?=[\s\"'`)]|$)"
    r"|\.env(?=[\s\"'`)]|$)"
    r"|credentials\.json"
    r")",
    re.IGNORECASE,
)


async def video_decode_error(path: Path) -> str | None:
    """Decode the first frame with ffmpeg; return the error, or None when
    it decodes. 2026-10-08 eval finding: an undecodable .mp4 went to the
    provider as video input, the provider's decoder 400'd, and the whole
    turn died with nothing delivered. A tool error lets the model carry on.
    Fails open (missing ffmpeg, timeout) — never blocks a good video."""
    import shutil
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-v", "error", "-i", str(path), "-frames:v", "1",
            "-f", "null", "-",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(proc.communicate(), timeout=20)
    except (OSError, asyncio.TimeoutError):
        return None
    text = err.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0 or "Invalid data" in text or "could not find codec" in text.lower():
        return (text.splitlines()[-1] if text else f"ffmpeg exit {proc.returncode}")[:300]
    return None


async def bash_syntax_check(command: str) -> str | None:
    """Parse-check a command with `bash -n`; return the parse error, or None.

    Models habitually write `\\'` inside single quotes — valid in Python/JSON,
    meaningless in bash — so prose arguments with apostrophes die as
    "unexpected EOF while looking for matching quote" (2026-09-05: the crayon
    portrait goal failed this way minutes after creation, inside a background
    script where the model never saw the error). Shared by the bash tool and
    script subagents so the error surfaces in-turn instead. Checker failures
    (missing bash, timeout) fail open — never block execution."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "bash", "-n", "-c", command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=5)
    except (OSError, asyncio.TimeoutError):
        return None
    if proc.returncode == 0:
        return None
    return (stderr.decode("utf-8", errors="replace").strip()
            or f"bash parse error (exit {proc.returncode})")[:500]


def _check_command_safety(command: str, *, db_path: Path | None,
                          data_dir: Path, config_dir: Path) -> str | None:
    """Return a reason string if the command violates sandbox rules, else None.

    Layered checks: DB clients, DB file references, configured sensitive paths
    (db_path / data_dir / config_dir), system/sensitive path patterns,
    path traversal, and privilege escalation.
    """
    if _DB_CLIENT_RE.search(command):
        return (
            "BLOCKED: direct database client detected. Do not query databases via bash. "
            "Use memory_*/contact_*/group_*/docs_* tools instead."
        )

    if _DB_TOKEN_RE.search(command):
        return (
            "BLOCKED: command references the bob database file or BOB_DB_PATH. "
            "The DB is off-limits via bash — use memory_*/contact_*/group_* tools."
        )

    if _PRIVILEGE_RE.search(command):
        return "BLOCKED: privilege escalation (sudo/su/pkexec/doas) is not allowed in the sandbox."

    for sensitive in (db_path, data_dir, config_dir):
        if sensitive is None:
            continue
        sp = str(sensitive)
        if not sp:
            continue
        if re.search(re.escape(sp) + r"(?=[\s\"'`)]|$|/)", command):
            return (
                f"BLOCKED: command references a path outside the workspace ({sp}). "
                "Stay inside the workspace directory; use the provided tools for data outside it."
            )

    if _SENSITIVE_PATH_RE.search(command):
        return (
            "BLOCKED: command references system paths, secrets, or config outside the workspace. "
            "Stay inside the workspace directory."
        )

    # Traversal is judged on path positions only (see _has_path_traversal);
    # every other check above still sees the whole command.
    if _has_path_traversal(command):
        return (
            "BLOCKED: path traversal (..) is not allowed. Stay inside the workspace; "
            "use absolute workspace paths if you need to reach a subdirectory."
        )

    return None


def _resolve_path(ctx: AppContext, path: str, *, restricted: bool = False) -> Path:
    """Resolve a path against the workspace dir.

    Accepts both absolute and workspace-relative paths:
    - Absolute path: must be within the workspace, returned as-is after validation.
    - Relative path: resolved against workspace root (backward compatible).
    ``restricted`` (untrusted principal) also refuses ``access: trusted``
    skill folders — the same boundary the restricted bash sandbox draws.
    """
    workspace = ctx.settings.harness.workspace_dir.expanduser().resolve()
    parsed = Path(path)
    if ".." in parsed.parts:
        raise ValueError(f"Path '{path}' escapes workspace directory")
    # Resolve BOTH forms before the containment check (2026-10-12): the
    # relative branch used to return workspace / path unresolved, so a
    # symlink inside the workspace pointing outside it passed.
    resolved = (parsed if parsed.is_absolute() else workspace / parsed).resolve()
    try:
        rel = resolved.relative_to(workspace)
    except ValueError:
        raise ValueError(f"Path '{path}' is outside the workspace directory")
    if restricted:
        from server.services.skill_loader import is_trusted_only_path
        if is_trusted_only_path(workspace, rel):
            raise ValueError(f"Path '{path}' is limited to trusted contacts")
    return resolved


def resolve_writable(ctx: AppContext, path: str, *, restricted: bool = False) -> Path:
    """``_resolve_path`` plus write-side refusals: the persona view
    (``self/``) is a read-only mirror of the repo bundle — edits there are
    discarded at boot and never reach the prompt, so writing it is always
    a mistake (persona changes go through git)."""
    resolved = _resolve_path(ctx, path, restricted=restricted)
    workspace = ctx.settings.harness.workspace_dir.expanduser().resolve()
    rel = resolved.relative_to(workspace)
    if rel.parts and rel.parts[0] == "self":
        raise ValueError(
            f"'{path}' is in the read-only persona view (self/) — it mirrors "
            "the repo bundle; persona changes go through git, not the workspace")
    return resolved


import re as _re

# Inline-sleep guard (2026-09-29): models wait with `sleep N` in bash —
# in-turn it holds the dispatch and burns the wall-clock budget (a turn
# died mid-sleep 2026-09-28); in a bg process it adds a redundant timer on
# top of the completion wake that already exists (final renders posted an
# hour late for no reason). The sleep tool is the front door; bash sleeps
# over 10s get redirected to it.
_INLINE_SLEEP_RE = _re.compile(
    r"(?:^|&&|;|\|\|)\s*sleep\s+([0-9]+(?:\.[0-9]+)?)", _re.MULTILINE)


# Service-manager guard (2026-10-13): inside the Landlock sandbox the user
# systemd bus is unreachable, so systemctl/systemd-run/journalctl fail with
# an opaque "Failed to connect to bus" — Bob burned five attempts on it
# restarting aus-legal. Answer with the tools that do work instead.
_SERVICE_MANAGER_RE = _re.compile(
    r"(?:^|[;&|(`]|\$\()\s*(?:sudo\s+)?(systemctl|systemd-run|journalctl)\b",
    _re.MULTILINE)


def _service_manager_hint(command: str) -> str | None:
    m = _SERVICE_MANAGER_RE.search(command)
    if not m:
        return None
    return (f"Error: not run — {m.group(1)} isn't available to you (no access "
            "to the service manager). Background processes are managed with "
            "the bg_start / bg_stop / bg_restart / bg_status / bg_logs tools. "
            "To start or restart a skill's server, use_skill that skill first "
            "— its doc has the exact bg_start command and health check.")


_FILE_HEREDOC_RE = _re.compile(
    r"^(?P<head>.*?)<<-?\s*(?P<q>['\"]?)(?P<tag>[A-Za-z_][A-Za-z0-9_]*)(?P=q)[^\n]*\n"
    r"(?P<body>.*?)^\s*(?P=tag)\s*$", _re.MULTILINE | _re.DOTALL)
_SHELL_HEAD_RE = _re.compile(r"(?:^|[\s;&|(])(?:ba|z|da)?sh(?:\s+-[a-z]+)*\s*$")


def _strip_file_heredocs(command: str) -> str:
    """Drop heredoc bodies that are DATA (cat > file <<EOF …) — a script
    written to disk doesn't sleep now (2026-10-09: writing an hourly-ads
    script that contained `sleep 3600` was refused twice, and Bob escaped
    the guard with printf). Bodies fed to a shell (bash <<EOF) still run
    inline, so they stay in."""
    def _drop(m: "_re.Match[str]") -> str:
        last_line = m.group("head").splitlines()[-1] if m.group("head") else ""
        if _SHELL_HEAD_RE.search(last_line.strip()):
            return m.group(0)
        return m.group("head") + "\n"
    return _FILE_HEREDOC_RE.sub(_drop, command or "")


def _inline_sleep_seconds(command: str) -> float | None:
    """Longest top-level `sleep N` in a command, or None. Best-effort:
    sleeps inside subshells/scripts are the sleep tool's job to catch,
    this catches the habitual plain form. Heredoc bodies written to files
    are data, not commands, and are ignored."""
    hits = _INLINE_SLEEP_RE.findall(_strip_file_heredocs(command or ""))
    if not hits:
        return None
    try:
        return max(float(h) for h in hits)
    except ValueError:
        return None


def make_workspace_tools(ctx: AppContext, *, session_key: str | None = None,
                         restricted: bool = False):
    """Create workspace tools bound to the given context.

    If session_key is provided, also includes an update_agenda tool.
    """

    _image_reads: dict[str, int] = {}
    _IMAGE_REREAD_LIMIT = 2

    @tool
    async def sleep(seconds: float, reason: str = "") -> str:
        """Wait before your next action. Sleeps of 10 seconds or less run
        inline (pacing, retry backoff). Anything longer is REFUSED — long
        waits must never hold the turn or add timers on top of wakes that
        already exist."""
        if seconds <= 0:
            return "Error: seconds must be positive."
        if seconds <= 10:
            await asyncio.sleep(seconds)
            return f"slept {seconds:g}s"
        room_note = (
            " This is a goal room: declare the wait with goal_wait(...) "
            "instead — it schedules the next round without holding "
            "anything." if (session_key or "").startswith("agent:goal-")
            else "")
        return (
            f"Error: not slept — {seconds:g}s is too long to wait inline "
            "(it would hold this conversation and burn the turn's "
            "wall-clock budget). Long waits already have a mechanism: "
            "run_bg_process WAKES YOU when its command finishes — do NOT "
            "add a sleep timer on top of it (a finished job once sat an "
            "extra hour because of exactly that). Pattern: (1) register "
            f"what you'll do on wake (add_goal(profile='promise'), or write it to the "
            "goal state) so the follow-through survives intervening "
            "messages; (2) run_bg_process(command='<the actual work>') "
            "and put the follow-up INSIDE the command or the task; "
            "(3) END YOUR TURN." + room_note)
    @tool
    async def bash(
        command: str,
    ) -> str:
        """Run a bash command in the workspace directory. The workspace is the cwd, so
        relative paths land there. The skill environment (BOB_* vars) is inherited.
        Output above 30000 chars is truncated — use head/tail/sed -n/grep to page
        through large files. Times out after 900s.

        Bob's Python venv at ~/bobenv is active — `python` and `pip` resolve there,
        and `pip install <pkg>` lands in ~/bobenv (shared across all skills; skills
        do not get their own venvs).

        To change an existing file, use edit_file / multi_edit (exact-text
        replace, returns a diff) — not sed or a heredoc rewrite of the whole file.
        To read a file you'll edit, or a big one, use read_file (numbered, paged).

        Temp files go in scratch/ (or $TMPDIR) — shared /tmp is not writable.

        SANDBOX: The workspace is the only allowed directory. Reaching outside it
        (DB clients, /etc, /home/bob/data, /home/bob/config, ~, .., sudo, secrets)
        is blocked. Use recall/find, contact_*, group_* and docs_* tools for data
        outside the workspace — do not try to bypass blocks via subshells, python,
        or symlinks."""
        workspace = ctx.settings.harness.workspace_dir.expanduser().resolve()
        settings = ctx.settings
        violation = _check_command_safety(
            command,
            db_path=settings.db_path,
            data_dir=settings.data_dir,
            config_dir=settings.config_dir,
        )
        if violation:
            logger.warning("bash blocked by sandbox: %r — %s", command, violation)
            return f"Error: {violation}"
        long_sleep = _inline_sleep_seconds(command)
        if long_sleep and long_sleep > 10:
            logger.warning("bash sleep redirected to sleep tool: %rs", command[:120])
            return (
                f"Error: not run — this command sleeps {long_sleep:g}s inline. "
                "Use the sleep tool for short waits; for anything longer, "
                "run_bg_process(command='<the work>') already WAKES you on "
                "completion — no sleep timer needed. Register the "
                f"follow-through first (add_goal(profile='promise') / goal state), then "
                "END YOUR TURN.")
        from server.services import bash_sandbox as _bs
        if _bs.active() and (hint := _service_manager_hint(command)):
            logger.warning("bash service-manager call redirected: %r", command[:120])
            return hint
        syntax_error = await bash_syntax_check(command)
        if syntax_error:
            logger.warning("bash blocked by syntax check: %r — %s", command, syntax_error)
            return (
                f"Error: shell syntax — {syntax_error}\n"
                "Fix the quoting. NOTE: a backslash does NOT escape an apostrophe "
                "inside single quotes ('\\'' is wrong); for prose arguments with "
                "apostrophes, write the text to a file and pass it by path "
                "(e.g. --prompt-file), or use a quoted heredoc.")
        if restricted and not _bs.active():
            # The restricted boundary is the kernel sandbox; the regex
            # filter alone can't hold it — fail closed.
            return ("Error: bash is unavailable in this conversation (the "
                    "person you're talking to isn't a trusted contact and the "
                    "kernel sandbox is off).")
        logger.info("bash%s: %s", " (restricted)" if restricted else "", command)
        venv_dir = settings.harness.venv_dir.expanduser()
        # Kernel sandbox (BOB_BASH_SANDBOX=landlock): the child is
        # Landlock-restricted to the workspace policy; unchanged when off.
        from server.services import bash_sandbox
        proc = await asyncio.create_subprocess_exec(
            *bash_sandbox.bash_argv(command, settings, restricted=restricted),
            cwd=str(workspace),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=bash_sandbox.clean_env(
                build_skill_env(workspace_dir=str(workspace), venv_dir=str(venv_dir)),
                settings, restricted=restricted),
        )
        turn_cap = TURN_BASH_TIMEOUT.get()
        timeout = min(_BASH_TIMEOUT_SECONDS, turn_cap) if turn_cap else _BASH_TIMEOUT_SECONDS
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            proc.kill()
            if turn_cap and timeout < _BASH_TIMEOUT_SECONDS:
                return (f"Error: command timed out after {timeout:.0f}s — this "
                        "conversation turn caps foreground commands so the chat "
                        "isn't blocked. For longer work, hand it off with "
                        "add_goal (the goal room can run long commands), or "
                        "start it with run_bg_process and you'll be woken when "
                        "it exits.")
            return f"Error: command timed out after {_BASH_TIMEOUT_SECONDS}s"

        out = stdout.decode("utf-8", errors="replace").strip()
        err = stderr.decode("utf-8", errors="replace").strip()

        if proc.returncode != 0:
            body = err or out
            prefix = f"Error (exit code {proc.returncode}):\n"
        else:
            body = out
            prefix = ""

        if len(body) > _BASH_MAX_OUTPUT_CHARS:
            body = body[:_BASH_MAX_OUTPUT_CHARS] + (
                f"\n... output truncated ({_BASH_MAX_OUTPUT_CHARS}/{len(body)} chars) "
                f"— use head/tail/sed -n/grep to page through"
            )
        return prefix + body

    @tool
    async def get_time() -> str:
        """Return the current local date and time with its timezone name and UTC offset, e.g. 'Tuesday 01 September 2026, 06:52 (AWST, UTC+08:00)'."""
        from datetime import datetime

        from server.services.prompt_assembler import format_local_now
        return (
            f"{format_local_now()}\n"
            f"(ISO: {datetime.now().astimezone().isoformat(timespec='seconds')})"
        )

    @tool
    async def read_image(
        path: str,
    ) -> ImageInjection:
        """Load an image from the workspace so you can see and analyze it. Supports PNG, JPG, GIF, WebP, and BMP; for MP4/MOV/M4V videos the first frame is shown. Path can be absolute (within workspace) or relative to workspace root. When comparing several images, note what each shows as you view it — older images in a long turn are elided from context."""
        resolved = _resolve_path(ctx, path, restricted=restricted)
        if not resolved.is_file():
            return ImageInjection(text=f"Error: '{path}' is not a file", data_url="")
        # Loop guard (2026-10-09: a 5-photo comparison re-read the same
        # photos 46 times in one turn as each read evicted another).
        key = str(resolved)
        _image_reads[key] = _image_reads.get(key, 0) + 1
        if _image_reads[key] > _IMAGE_REREAD_LIMIT:
            return ImageInjection(
                text=(f"Not re-loaded: you have already viewed {path} "
                      f"{_image_reads[key] - 1} times this turn. Work from what "
                      "you observed; answer now rather than re-reading."),
                data_url="")

        suffix = resolved.suffix.lower()
        _MIME_MAP = {
            ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
        }
        if suffix in (".mp4", ".mov", ".m4v"):
            # History stubs point at videos too — serve the same cached first
            # frame the prompt assembler would have inlined.
            from server.services.prompt_assembler import _extract_video_frame
            frame_path = _extract_video_frame(str(resolved))
            if not frame_path:
                return ImageInjection(
                    text=f"Error: could not extract a frame from '{path}'",
                    data_url="",
                )
            data = Path(frame_path).read_bytes()
            b64 = base64.b64encode(data).decode()
            return ImageInjection(
                text=f"First frame of video at {path} ({len(data)} bytes)",
                data_url=f"data:image/jpeg;base64,{b64}",
            )
        mime = _MIME_MAP.get(suffix)
        if not mime:
            return ImageInjection(text=f"Error: '{path}' is not a supported image format (use png, jpg, gif, webp, bmp, mp4, mov, or m4v)", data_url="")

        data = resolved.read_bytes()
        b64 = base64.b64encode(data).decode()
        return ImageInjection(
            text=f"Image loaded from {path} ({len(data)} bytes)",
            data_url=f"data:{mime};base64,{b64}",
        )

    @tool
    async def use_skill(
        skill_name: str,
    ) -> str:
        """Load the full instructions for a skill by name. Returns the skill's instructions
        and the path to its directory so you can run its scripts via bash with correct paths."""
        from server.services.skill_loader import load_skill
        return load_skill(ctx.settings.harness.workspace_dir, skill_name,
                          restricted=restricted)

    # One native-video injection per tool set (≈ per turn): closure state,
    # since make_workspace_tools is built per dispatch.
    video_sent = {"n": 0}

    @tool
    async def read_video(
        path: str,
    ) -> VideoInjection | str:
        """Load a workspace video file (mp4/m4v/mov/webm/mpeg) so you can actually
        watch it — the model sees the footage itself, motion and sequence, not just
        a frame. Keep clips small and short (≤20MB; transcode long or high-res
        video down first, e.g. ffmpeg -vf scale=854:-2,fps=5 -t 120 -crf 30).
        One video per turn; use read_image for stills and frame sequences."""
        resolved = _resolve_path(ctx, path, restricted=restricted)
        if not resolved.is_file():
            return f"Error: '{path}' is not a file"
        mime = _VIDEO_MIME.get(resolved.suffix.lower())
        if not mime:
            return (f"Error: '{path}' is not a supported video format "
                    f"(use mp4, m4v, mov, webm, or mpeg)")
        size = resolved.stat().st_size
        if size > _VIDEO_MAX_BYTES:
            return (f"Error: video is {size} bytes, over the {_VIDEO_MAX_BYTES}-byte cap — "
                    "transcode it smaller first (ffmpeg -vf scale=854:-2,fps=5 -crf 30, "
                    "trim duration with -t)")
        if video_sent["n"]:
            return ("Error: only one video per turn — one was already loaded. "
                    "read_image individual extracted frames for more detail.")
        bad = await video_decode_error(resolved)
        if bad:
            return (f"Error: '{path}' is not a decodable video ({bad}) — it may "
                    "be truncated, corrupt or not really video. Check it with "
                    "ffprobe, or re-render it.")
        video_sent["n"] += 1
        data = resolved.read_bytes()
        b64 = base64.b64encode(data).decode()
        return VideoInjection(
            text=f"Video loaded from {path} ({len(data)} bytes, {mime})",
            data_url=f"data:{mime};base64,{b64}",
            path=str(resolved),
        )

    tools = [bash, sleep, get_time, read_image, use_skill, read_video]

    from server.services.file_tools import file_tools_enabled, make_file_tools
    if file_tools_enabled():
        tools.extend(make_file_tools(ctx, restricted=restricted))

    if session_key:
        @tool
        async def update_agenda(agenda: str) -> str:
            """Update the agenda for this session. The agenda extends the system prompt,
            guiding your behavior for all subsequent turns. Replace the full agenda text —
            use this to mark tasks complete, add new goals, or change your instructions."""
            from server.services.session_agenda_service import SessionAgendaService
            await SessionAgendaService(ctx).set_agenda(session_key, agenda)
            return json.dumps({"ok": True})

        tools.append(update_agenda)

        # Utility conversations (docs/utility-conversations-plan.md Part 3):
        # self-serve sensation routing, owner-approved at creation/widening.
        from server.services.utility_conversations import (
            make_sensation_route_tools,
        )
        tools.extend(make_sensation_route_tools(ctx, session_key))

    return tools
