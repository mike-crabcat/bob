"""Discover and load skills from workspace/skills/ into the system prompt."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Module-level caches keyed by mtime hash.
_skills_cache: tuple[Any, str] | None = None
_index_cache: tuple[Any, str] | None = None

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def _parse_frontmatter(text: str) -> dict[str, str]:
    """Extract YAML-like frontmatter key: value pairs from text."""
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}
    result: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            result[key.strip()] = value.strip()
    return result


def _scan_skills(workspace_dir: Path) -> dict[str, float]:
    """Return {skill_name: mtime} for all skills with a skill.md or SKILL.md."""
    skills_dir = workspace_dir / "skills"
    if not skills_dir.is_dir():
        return {}
    mtimes: dict[str, float] = {}
    for skill_path in sorted(skills_dir.iterdir()):
        if not skill_path.is_dir():
            continue
        md = skill_path / "skill.md"
        if not md.is_file():
            md = skill_path / "SKILL.md"
        if md.is_file():
            mtimes[skill_path.name] = md.stat().st_mtime
    return mtimes


def trusted_only_skills(workspace_dir: Path) -> dict[str, list[int]]:
    """{skill_name: daemon ports} for skills whose frontmatter says
    ``access: trusted`` (optional ``ports: 5000, 8791``). Untrusted sessions
    can't load them, read their folders (API keys, caches) or reach their
    ports — enforced in use_skill, the file tools and the bash/bg sandbox
    (2026-12-20: an untrusted DM pulled the house cameras via bash because
    "Mike only" lived in the skill's prose)."""
    skills_dir = workspace_dir.expanduser() / "skills"
    out: dict[str, list[int]] = {}
    for name in _scan_skills(workspace_dir.expanduser()):
        md = skills_dir / name / "skill.md"
        if not md.is_file():
            md = skills_dir / name / "SKILL.md"
        try:
            fm = _parse_frontmatter(md.read_text(encoding="utf-8"))
        except OSError:
            continue
        if fm.get("access", "").strip().lower() == "trusted":
            out[name] = [int(p) for p in re.split(r"[,\s]+", fm.get("ports", ""))
                         if p.isdigit()]
    return out


# Always hidden from untrusted principals: every bg job's log (trusted
# daemons' output included) — their own jobs' logs come via bg_logs.
_ALWAYS_HIDDEN = (".bg",)


def trusted_only_paths(workspace_dir: Path) -> set[str]:
    """Workspace-relative paths an untrusted principal can't touch: each
    ``access: trusted`` skill's folder, the extra data dirs it declares
    (``paths: bobmerch``), and bg job logs."""
    ws = workspace_dir.expanduser()
    out: set[str] = set(_ALWAYS_HIDDEN)
    for name in trusted_only_skills(ws):
        out.add(f"skills/{name}")
        md = ws / "skills" / name / "skill.md"
        if not md.is_file():
            md = ws / "skills" / name / "SKILL.md"
        fm = _parse_frontmatter(md.read_text(encoding="utf-8"))
        out.update(p.strip("/") for p in re.split(r"[,\s]+", fm.get("paths", ""))
                   if p.strip("/") and ".." not in p)
    return out


def is_trusted_only_path(workspace_dir: Path, rel: Path) -> bool:
    """True when workspace-relative ``rel`` sits under a trusted-only path."""
    parts = rel.parts
    return any(parts[:len(Path(h).parts)] == Path(h).parts
               for h in trusted_only_paths(workspace_dir))


_CLIP_CHARS = 170


def _clip(text: str) -> str:
    """First clause(s) of a trigger/description, ≤ _CLIP_CHARS, cut at a
    clause boundary where possible."""
    t = " ".join(str(text).split())
    if t.lower().startswith("when "):
        t = t[0].upper() + t[1:]
    if len(t) <= _CLIP_CHARS:
        return t
    cut = t[:_CLIP_CHARS]
    for sep in ("; ", " — ", ". ", ", or ", " (", ", "):
        i = cut.rfind(sep)
        if i > 60:
            return cut[:i].rstrip(",;:— (") + " …"
    return cut.rsplit(" ", 1)[0] + " …"


def load_skills_index(workspace_dir: Path) -> str:
    """Return a compact skill index (name, path, description, trigger) for the system prompt."""
    global _index_cache

    workspace_dir = workspace_dir.expanduser()
    mtimes = _scan_skills(workspace_dir)
    if not mtimes:
        return ""

    mtime_hash = (str(workspace_dir), tuple(sorted(mtimes.items())))
    if _index_cache is not None and _index_cache[0] == mtime_hash:
        return _index_cache[1]

    skills_dir = workspace_dir / "skills"
    lines: list[str] = []
    lines.append(
        "Each line says when the skill applies. When one matches the request, call "
        "`use_skill` with its name — that loads the full instructions, script "
        "paths and gotchas (never guess them from this list).\n"
        "\n"
        "SLOW SCRIPTS: if a skill script is expected to take more than ~10 seconds "
        "(image generation, browser automation, PDF/video rendering), do NOT run it "
        "with the bash tool — that blocks this whole conversation. Instead: send the "
        "user a short ack first, then run_bg_process(command='<the exact bash "
        "command>') and end your turn. Output is captured to the job log "
        "automatically — don't redirect inside the command. You'll be woken with "
        "the output when it finishes; send the artifact then.\n"
    )
    for skill_name in sorted(mtimes):
        md = skills_dir / skill_name / "skill.md"
        if not md.is_file():
            md = skills_dir / skill_name / "SKILL.md"
        content = md.read_text(encoding="utf-8").strip()
        fm = _parse_frontmatter(content)
        desc = fm.get("description", "")
        trigger = fm.get("trigger", "")
        # One line per skill (prompt layout plan Phase 2, 2026-10-11): WHEN
        # to use it is what selection needs; the full description, trigger
        # and instructions arrive with use_skill. 14.6k → ~6k chars.
        when = _clip(trigger or desc)
        lines.append(f"- **{skill_name}** — {when}")

    combined = "\n".join(lines)
    _index_cache = (mtime_hash, combined)
    logger.info("Skills index: %d skills, %d chars", len(mtimes), len(combined))
    return combined


def load_skill(workspace_dir: Path, skill_name: str, *,
               restricted: bool = False) -> str:
    """Load a single skill's full instructions, prefixed with its directory path.
    ``restricted`` (untrusted principal) refuses ``access: trusted`` skills."""
    workspace_dir = workspace_dir.expanduser()
    if restricted and skill_name in trusted_only_skills(workspace_dir):
        return (f"Error: skill '{skill_name}' is limited to trusted contacts — "
                "the person you're talking to isn't one. Say so plainly; don't "
                "work around it.")
    skill_dir = workspace_dir / "skills" / skill_name
    md = skill_dir / "skill.md"
    if not md.is_file():
        md = skill_dir / "SKILL.md"
    if not md.is_file():
        return f"Error: skill '{skill_name}' not found"
    content = md.read_text(encoding="utf-8").strip()
    return f"Skill: {skill_name}\nPath: {skill_dir.resolve()}/\n\n{content}"


def load_skills_prompt(workspace_dir: Path) -> str:
    """Load full skill.md content for all skills. Used for testing/diagnostics."""
    global _skills_cache

    workspace_dir = workspace_dir.expanduser()
    mtimes = _scan_skills(workspace_dir)
    if not mtimes:
        return ""

    mtime_hash = (str(workspace_dir), tuple(sorted(mtimes.items())))
    if _skills_cache is not None and _skills_cache[0] == mtime_hash:
        return _skills_cache[1]

    skills_dir = workspace_dir / "skills"
    parts: list[str] = []
    for skill_name in sorted(mtimes):
        md = skills_dir / skill_name / "skill.md"
        if not md.is_file():
            md = skills_dir / skill_name / "SKILL.md"
        content = md.read_text(encoding="utf-8").strip()
        if content:
            parts.append(content)

    if not parts:
        return ""

    combined = "\n\n---\n\n".join(parts)
    _skills_cache = (mtime_hash, combined)
    logger.info(
        "Skills loaded: dir=%s count=%d chars=%d",
        skills_dir, len(parts), len(combined),
    )
    return combined
