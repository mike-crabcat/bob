"""Kernel sandbox for Bob's bash tool (Landlock, 2026-10-12).

The regex preflight (``workspace_tools._check_command_safety``) is
bypassable by construction. Landlock enforces the workspace boundary in
the kernel instead: each bash call execs through ``landlock_exec.py``,
which restricts only that child tree — the server stays unconfined.

Policy (built from settings so the systemd primary and Docker instances
share it):
- read+write: the workspace, the shared skill venv, /dev/null|tty
- read-only: system + toolchain dirs (see ``_RO_SYSTEM`` / extras)
- nothing else: ~/data (bob.db), ~/config (secrets), ~/.ssh, rest of $HOME
- TCP connect: an allowlist of ports — Bob's own API port is never in it
- scope: signals/abstract unix sockets confined (can't signal bob.service)

Mode: ``BOB_BASH_SANDBOX=landlock|off`` (default off until the replay
gate passes). If Landlock is unavailable (Docker seccomp, old kernel, a
Mac VM) the tool degrades LOUDLY to the regex filter — startup logs which
mode is live. Verified on this box: ABI 8; bob.db, ~/config/.env,
/proc/<bob>/environ, kill(bob), :8420 all denied; ~20 ms per call.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

LAUNCHER = Path(__file__).with_name("landlock_exec.py")
# System python, not the server's venv/Linuxbrew one: its stdlib lives
# under /usr, which the policy grants read-only.
LAUNCHER_PYTHON = "/usr/bin/python3"

_RO_SYSTEM = (
    "/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32",
    "/etc", "/proc", "/sys", "/dev",
    "/run/systemd/resolve",          # /etc/resolv.conf points here (DNS)
    "/var/cache/fontconfig",
    "/opt/google",                    # chrome binary (browser skill)
    "/home/linuxbrew/.linuxbrew",     # ffmpeg/ffprobe/sqlite3 + bobenv's python
)
_RW_DEVICES = ("/dev/null", "/dev/zero", "/dev/tty", "/dev/pts", "/dev/shm")

# TCP connect allowlist (2026-10-12 skills audit). 80/443 web; 9223 Bob's
# headless Chrome CDP; 9222 the operator's Chrome CDP (browser skill uses
# it today); local skill daemons: 8460 perth, 8791 cryptobro, 8017
# aus-legal, 8787/8788 share-files, 8010/8012 radio, 5000 frigate, 8466
# mystery-atlas (game daemon; its story secrets stay outside the sandbox); 1400
# Sonos (LAN). Deliberately ABSENT: 8420 Bob's API, 8430 the WhatsApp
# bridge, 8443/5173 dashboard, 18789/18791 OpenClaw, 11434 ollama.
# Override with BOB_BASH_SANDBOX_PORTS="80,443,…". Bob's own API port is
# removed even if listed.
_DEFAULT_PORTS = (80, 443, 9223, 9222, 8460, 8791, 8017, 8787, 8788,
                  8010, 8012, 5000, 8466, 1400)

# Private scratch dir, exported as TMPDIR — shared /tmp holds other
# processes' files (agent transcripts, eval worlds), so it isn't granted.
SANDBOX_TMP = Path("/tmp/bob-sandbox")
# Untrusted principals get their own: the shared one holds trusted turns'
# output (2026-12-20: live camera frames landed in /tmp/bob-sandbox).
SANDBOX_TMP_RESTRICTED = Path("/tmp/bob-sandbox-restricted")

# Env the sandboxed shell gets. Everything else is dropped: config.py
# loads ~/config/.env into os.environ, so the old inherit-everything env
# handed bash every secret (Twilio, BOB_STIMULUS_TOKEN, bridge token, …).
# The four mapped API keys stay — skills use them by design.
_ENV_KEEP = (
    "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "USER", "LOGNAME",
    "BOB_WORKSPACE_DIR", "BOB_WORKSPACE",
    "OPENAI_API_KEY", "OPENAI_BASE_URL", "AGENTMAIL_API_KEY",
    "GOOGLE_PLACES_API_KEY", "GIPHY_API_KEY",
)

_ENV_TRUSTED_ONLY = ("AGENTMAIL_API_KEY",)


def mode() -> str:
    raw = os.getenv("BOB_BASH_SANDBOX", "off").strip().lower()
    return "landlock" if raw == "landlock" else "off"


@lru_cache(maxsize=1)
def landlock_abi() -> int:
    """Landlock ABI via the launcher's --probe (0 = unavailable)."""
    if not (Path(LAUNCHER_PYTHON).exists() and LAUNCHER.exists()):
        return 0
    try:
        out = subprocess.run(
            [LAUNCHER_PYTHON, "-I", "-S", str(LAUNCHER), "--probe"],
            capture_output=True, text=True, timeout=10)
        return int(out.stdout.strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def active() -> bool:
    return mode() == "landlock" and landlock_abi() >= 1


def _extra(env_key: str) -> list[str]:
    return [p for p in os.getenv(env_key, "").split(":") if p.strip()]


def _restricted_workspace(workspace: Path, hidden: set[str]) -> tuple[list[str], list[str]]:
    """(rw grants, list-only dirs) for an untrusted principal: every
    workspace entry except the trusted-only paths (skill_loader.
    trusted_only_paths). Landlock only allows, so a dir that contains a
    hidden path is split into its children and itself made list-only (no
    new files at that level); symlinked entries are never granted (they
    could point outside or into a hidden path)."""
    rw: list[str] = []
    listed: list[str] = []

    def walk(d: Path, rel: str) -> None:
        listed.append(str(d))
        for entry in sorted(d.iterdir()):
            sub = f"{rel}{entry.name}"
            if entry.is_symlink() or sub in hidden:
                continue
            if entry.is_dir() and any(h.startswith(sub + "/") for h in hidden):
                walk(entry, sub + "/")
            else:
                rw.append(str(entry))

    walk(workspace, "")
    return rw, listed


def policy(settings: Any, *, restricted: bool = False) -> dict[str, Any]:
    """The Landlock policy. ``restricted`` is the untrusted-principal
    variant: ``access: trusted`` skill folders unreadable, their daemon
    ports unreachable, and a private TMPDIR."""
    home = Path.home()
    ws = settings.harness.workspace_dir.expanduser().resolve()
    workspace = str(ws)
    venv = str(settings.harness.venv_dir.expanduser())
    hidden: dict[str, list[int]] = {}
    ws_grants, listed = [workspace], []
    if restricted:
        from server.services.skill_loader import trusted_only_paths, trusted_only_skills
        hidden = trusted_only_skills(ws)
        ws_grants, listed = _restricted_workspace(ws, trusted_only_paths(ws))
    tmp = SANDBOX_TMP_RESTRICTED if restricted else SANDBOX_TMP
    # The shared venv runs trusted code too — untrusted shells can use it,
    # not plant packages in it.
    rw = [*ws_grants, *([] if restricted else [venv]), str(tmp), *_RW_DEVICES,
          *_extra("BOB_BASH_SANDBOX_RW")]
    # Machine-specific read-only extras (e.g. the workspace docs symlink
    # targets) ride BOB_BASH_SANDBOX_RO="/a:/b". Workspace symlink targets
    # are NEVER auto-granted — Bob could plant one pointing at ~/config.
    ro = [*_RO_SYSTEM,
          *([venv] if restricted else []),
          str(home / ".local" / "bin"),
          str(home / ".local" / "share" / "claude"),
          str(home / ".gitconfig"),
          *_extra("BOB_BASH_SANDBOX_RO")]
    raw_ports = os.getenv("BOB_BASH_SANDBOX_PORTS", "")
    ports = ([int(p) for p in raw_ports.split(",") if p.strip().isdigit()]
             if raw_ports.strip() else list(_DEFAULT_PORTS))
    own = int(getattr(settings, "port", 8420) or 8420)
    closed = {p for ps in hidden.values() for p in ps}
    ports = sorted({p for p in ports if p != own and p not in closed})
    out: dict[str, Any] = {"rw": rw, "ro": ro, "tcp_connect": ports,
                           "scope": True, "seccomp": True}
    if restricted:
        out["list"] = listed
    return out


def wrap(argv: list[str], settings: Any, *, restricted: bool = False) -> list[str]:
    """argv for a sandboxed exec, or argv unchanged when not active."""
    if not active():
        return argv
    tmp = SANDBOX_TMP_RESTRICTED if restricted else SANDBOX_TMP
    tmp.mkdir(mode=0o700, exist_ok=True)
    return [LAUNCHER_PYTHON, "-I", "-S", str(LAUNCHER),
            "--policy", json.dumps(policy(settings, restricted=restricted)),
            "--", *argv]


def bash_argv(command: str, settings: Any, *, restricted: bool = False) -> list[str]:
    """The bash tool's argv: sandboxed shells skip rc files (~/.bashrc is
    outside the policy — every call would warn)."""
    if active():
        return wrap(["bash", "--norc", "--noprofile", "-c", command], settings,
                    restricted=restricted)
    return ["bash", "-c", command]


def restricted_shell_command(command: str, settings: Any) -> str:
    """A shell command string that runs ``command`` under the restricted
    policy — for bg jobs, which otherwise run outside the sandbox. Stored as
    the job's command, so keep-alive revives and bg_restart stay jailed
    (the private TMPDIR is recreated first: /tmp is wiped at reboot)."""
    tmp = shlex.quote(str(SANDBOX_TMP_RESTRICTED))
    env = ["env", *(f"-u{k}" for k in _ENV_TRUSTED_ONLY), f"TMPDIR={SANDBOX_TMP_RESTRICTED}"]
    return (f"mkdir -p -m 700 {tmp} && exec {shlex.join(env)} "
            + shlex.join(bash_argv(command, settings, restricted=True)))


def unwrap_restricted(command: str) -> str | None:
    """The inner command of one wrapped by ``restricted_shell_command`` (a
    stored jailed bg job), else None. Callers re-check and re-wrap the inner
    command with a freshly built policy — the stored policy JSON is never
    trusted, so a hand-made "wrapper" can't smuggle in a wider grant."""
    if not command.startswith(f"mkdir -p -m 700 {SANDBOX_TMP_RESTRICTED} && exec env "):
        return None
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    if len(parts) < 2 or parts[-2] != "-c":
        return None
    return parts[-1]


def clean_env(env: dict[str, str], settings: Any, *,
              restricted: bool = False) -> dict[str, str]:
    """Allowlist-only env for a sandboxed shell; unchanged when inactive.
    Caches/config are redirected into the workspace (HOME's are denied).
    Restricted shells also lose Bob's mailbox key (his email holds the
    owner's correspondence) and get a private TMPDIR."""
    if not active():
        return env
    workspace = settings.harness.workspace_dir.expanduser().resolve()
    out = {k: env[k] for k in _ENV_KEEP if env.get(k)
           and not (restricted and k in _ENV_TRUSTED_ONLY)}
    # A fixed PATH, not the service's: bob.service runs under `uv run`, so
    # its PATH leads with the repo .venv (ungranted) — python3 would resolve
    # there and die. Skill venv first, then the granted toolchain dirs.
    home = Path.home()
    venv = settings.harness.venv_dir.expanduser()
    has_venv = (venv / "bin" / "python").exists()
    path = [*([str(venv / "bin")] if has_venv else []),
            str(home / ".local" / "bin"), "/usr/local/bin", "/usr/bin", "/bin",
            "/home/linuxbrew/.linuxbrew/bin"]
    out.update({
        "PATH": ":".join(path),
        "HOME": str(Path.home()),
        "SHELL": "/bin/bash",
        "TMPDIR": str(SANDBOX_TMP_RESTRICTED if restricted else SANDBOX_TMP),
        "XDG_CACHE_HOME": str(workspace / ".cache"),
        "XDG_CONFIG_HOME": str(workspace / ".config"),
        "PIP_CACHE_DIR": str(workspace / ".cache" / "pip"),
        "npm_config_cache": str(workspace / ".cache" / "npm"),
        "MPLCONFIGDIR": str(workspace / ".cache" / "matplotlib"),
    })
    if has_venv:   # only ever the skill venv — never the service's own
        out["VIRTUAL_ENV"] = str(venv)
    return out


def log_startup_mode() -> None:
    m, abi = mode(), landlock_abi()
    if m == "landlock" and abi >= 1:
        logger.info("bash sandbox: landlock ABI %d (kernel-enforced)", abi)
    elif m == "landlock":
        logger.warning("bash sandbox: LANDLOCK REQUESTED BUT UNAVAILABLE — "
                       "falling back to the regex filter only")
    else:
        logger.info("bash sandbox: off (regex filter only; landlock ABI %d "
                    "available)", abi)
