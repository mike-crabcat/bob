"""Trusted-only skills enforced in the runtime (2026-12-20 camera-montage
incident): an untrusted DM got a live montage of the house cameras because
"Mike only" lived in the frigate skill's prose while bash could run it.

A skill whose frontmatter says ``access: trusted`` (optional ``ports:``) is
out of reach for a restricted (untrusted) principal: use_skill refuses it,
the file tools and media sends refuse its folder, and the restricted
Landlock policy grants neither the folder nor its daemon ports. bg jobs from
a restricted principal run inside that same policy.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from server.services import bash_sandbox
from server.services.skill_loader import load_skill, trusted_only_skills
from server.services.whatsapp_bridge_service._media import resolve_sendable_media
from server.services.workspace_tools import _resolve_path, make_workspace_tools

needs_landlock = pytest.mark.skipif(
    bash_sandbox.landlock_abi() < 1, reason="Landlock unavailable here")


def _skill(ws: Path, name: str, extra: str = "") -> Path:
    d = ws / "skills" / name
    d.mkdir(parents=True)
    (d / "skill.md").write_text(
        f"---\nname: {name}\n{extra}description: x\n---\nbody\n", encoding="utf-8")
    return d


@pytest.fixture
def world(tmp_path: Path) -> SimpleNamespace:
    ws = tmp_path / "workspace"
    ws.mkdir()
    cams = _skill(ws, "cams", "access: trusted\nports: 5000\npaths: camdata\n")
    (ws / "camdata").mkdir()
    (ws / "camdata" / "ledger.json").write_text("{}")
    (ws / ".bg" / "logs").mkdir(parents=True)
    (ws / ".bg" / "logs" / "cryptod.log").write_text("balance 97")
    (cams / "api_key").write_text("CAMKEY")
    (cams / "snap.jpg").write_bytes(b"\xff\xd8jpg")
    weather = _skill(ws, "weather")
    (weather / "notes.txt").write_text("sunny")
    (ws / "scratch").mkdir()
    (ws / "sneaky").symlink_to(cams)
    settings = SimpleNamespace(
        harness=SimpleNamespace(workspace_dir=ws, venv_dir=tmp_path / "bobenv"),
        db_path=tmp_path / "data" / "bob.db", data_dir=tmp_path / "data",
        config_dir=tmp_path / "config", port=8420)
    return SimpleNamespace(ws=ws, settings=settings,
                           ctx=SimpleNamespace(settings=settings))


def test_frontmatter_declares_trusted_only(world: SimpleNamespace) -> None:
    assert trusted_only_skills(world.ws) == {"cams": [5000]}


def test_use_skill_refuses_restricted(world: SimpleNamespace) -> None:
    assert "limited to trusted contacts" in load_skill(world.ws, "cams", restricted=True)
    assert "body" in load_skill(world.ws, "cams")
    assert "body" in load_skill(world.ws, "weather", restricted=True)


def test_file_paths_refused_for_restricted(world: SimpleNamespace) -> None:
    with pytest.raises(ValueError, match="trusted contacts"):
        _resolve_path(world.ctx, "skills/cams/api_key", restricted=True)
    with pytest.raises(ValueError, match="trusted contacts"):   # via a symlink
        _resolve_path(world.ctx, "sneaky/api_key", restricted=True)
    for p in ("camdata/ledger.json", ".bg/logs/cryptod.log"):
        with pytest.raises(ValueError, match="trusted contacts"):
            _resolve_path(world.ctx, p, restricted=True)
    assert _resolve_path(world.ctx, "skills/cams/api_key").is_file()
    assert _resolve_path(world.ctx, "skills/weather/notes.txt", restricted=True)


def test_media_send_refused_for_restricted(world: SimpleNamespace) -> None:
    out = resolve_sendable_media(world.ws, "skills/cams/snap.jpg", restricted=True)
    assert isinstance(out, str) and "trusted contacts" in out
    assert isinstance(resolve_sendable_media(world.ws, "skills/cams/snap.jpg"), Path)


def test_restricted_policy_shape(monkeypatch: pytest.MonkeyPatch,
                                 world: SimpleNamespace) -> None:
    monkeypatch.setenv("BOB_BASH_SANDBOX_PORTS", "443,5000")
    pol = bash_sandbox.policy(world.settings, restricted=True)
    ws = world.ws.resolve()
    assert str(ws) not in pol["rw"]                      # root is list-only
    assert str(ws) in pol["list"]
    assert str(ws / "skills" / "weather") in pol["rw"]
    assert str(ws / "scratch") in pol["rw"]
    assert not any(x in p for x in ("cams", "sneaky", "camdata", ".bg")
                   for p in pol["rw"] + pol["ro"])
    assert pol["tcp_connect"] == [443]
    venv = str(world.settings.harness.venv_dir)
    assert venv in pol["ro"] and venv not in pol["rw"]
    full = bash_sandbox.policy(world.settings)
    assert str(ws) in full["rw"] and 5000 in full["tcp_connect"]


def test_bg_wrapper_round_trip(monkeypatch: pytest.MonkeyPatch,
                               world: SimpleNamespace) -> None:
    monkeypatch.setattr(bash_sandbox, "active", lambda: True)
    inner = "python3 x.py --say 'it''s fine' && echo \"done\""
    cmd = bash_sandbox.restricted_shell_command(inner, world.settings)
    assert bash_sandbox.unwrap_restricted(cmd) == inner
    assert "-uAGENTMAIL_API_KEY" in cmd and str(bash_sandbox.LAUNCHER) in cmd
    assert bash_sandbox.unwrap_restricted("echo hi") is None


async def _bash(ctx: SimpleNamespace, command: str, *, restricted: bool) -> str:
    tools = {t.name: t.handler for t in make_workspace_tools(ctx, restricted=restricted)}
    return str(await tools["bash"](command))


async def test_restricted_bash_fails_closed_without_sandbox(
        monkeypatch: pytest.MonkeyPatch, world: SimpleNamespace) -> None:
    monkeypatch.setenv("BOB_BASH_SANDBOX", "off")
    assert "unavailable" in await _bash(world.ctx, "echo hi", restricted=True)


@needs_landlock
async def test_restricted_bash_cannot_read_trusted_skill(
        monkeypatch: pytest.MonkeyPatch, world: SimpleNamespace) -> None:
    monkeypatch.setenv("BOB_BASH_SANDBOX", "landlock")
    async def bash(cmd: str) -> str:
        return await _bash(world.ctx, cmd, restricted=True)

    out = await bash("cat skills/cams/api_key")
    assert "Permission denied" in out and "CAMKEY" not in out
    out = await bash("cat sneaky/api_key")
    assert "CAMKEY" not in out
    assert await bash("cat skills/weather/notes.txt") == "sunny"
    assert "balance" not in await bash("cat .bg/logs/cryptod.log")
    assert "Permission denied" in await bash("cat camdata/ledger.json")
    assert await bash("echo ok > scratch/t && cat scratch/t") == "ok"
    assert "cams" in await bash("ls skills")
    # The same session unrestricted still reads it.
    assert await _bash(world.ctx, "cat skills/cams/api_key", restricted=False) == "CAMKEY"
