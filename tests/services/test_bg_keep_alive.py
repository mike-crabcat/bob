"""Keep-alive background daemons are restarted by the watcher after a crash
or reboot, capped per hour, then retried at growing delays, with one owner
alert once those run out (2026-10-13: a 6 Oct reboot left frigate-watchd and
aus-legal dead for a week; 2026-10-25: delayed retries after the 23 Oct power
cut, when a failed boot-time restart was final)."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, patch

import pytest

from server.repositories.bg_jobs import BgJobsRepository
from server.services import process_tools
from server.services.process_tools import make_process_tools, poll_bg_jobs

GONE = {"LoadState": "not-found", "ActiveState": "inactive", "SubState": "dead"}


@pytest.fixture
def ws(ctx, monkeypatch, tmp_path):
    monkeypatch.setattr(ctx.settings.harness, "workspace_dir", tmp_path)
    monkeypatch.setattr(process_tools, "_systemd_run_available", True)
    calls: list[dict] = []

    async def fake_spawn(inner_ctx, name, command, log, *, collect=True,
                         ttl_seconds=0, remain_after_exit=False):
        calls.append({"name": name, "command": command})
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("Traceback: boom\n")
        return os.getpid()

    monkeypatch.setattr(process_tools, "_spawn_systemd", fake_spawn)
    monkeypatch.setattr(process_tools, "_run_cmd", AsyncMock(return_value=(0, "")))
    return calls


def _tools(ctx):
    return {t.name: t for t in make_process_tools(ctx, "agent:main:whatsapp:dm:1")}


async def _start(ctx, name, **kw):
    return await _tools(ctx)["bg_start"].handler(name=name, command="python3 serve.py", **kw)


async def test_dead_keep_alive_daemon_is_restarted(ctx, ws, monkeypatch):
    assert "Keep-alive" in await _start(ctx, "svc", keep_alive=True)
    monkeypatch.setattr(process_tools, "_unit_state", AsyncMock(return_value=GONE))
    await poll_bg_jobs(ctx)                     # reboot: unit gone
    repo = BgJobsRepository(ctx.db)
    row = await repo.get_running_by_name("svc")
    assert row is not None and row["keep_alive"] == 1
    assert [c["name"] for c in ws] == ["svc", "svc"]
    assert row["command"] == "python3 serve.py"


async def test_plain_daemon_and_stopped_daemon_stay_down(ctx, ws, monkeypatch):
    await _start(ctx, "oneoff")                                   # no keep_alive
    await _start(ctx, "kept", keep_alive=True)
    await _tools(ctx)["bg_stop"].handler(name="kept")            # deliberate stop
    monkeypatch.setattr(process_tools, "_unit_state", AsyncMock(return_value=GONE))
    await poll_bg_jobs(ctx)
    repo = BgJobsRepository(ctx.db)
    assert await repo.get_running_by_name("oneoff") is None
    assert await repo.get_running_by_name("kept") is None
    assert [c["name"] for c in ws] == ["oneoff", "kept"]       # nothing respawned


def _owner_alert():
    send = AsyncMock(return_value={"ok": True})
    return send, (
        patch("server.services.effects.emit_and_deliver", new=send),
        patch("server.services.steering.owner_contact",
              new=AsyncMock(return_value={"phone_number": "+61400000001"})))


async def _make_due(ctx):
    """Fast-forward every parked retry to now."""
    await ctx.db.execute(
        "UPDATE bg_jobs SET revive_at = '2000-01-01T00:00:00+00:00' "
        "WHERE revive_at IS NOT NULL")


async def test_crash_loop_backs_off_then_gives_up_and_alerts_once(ctx, ws, monkeypatch):
    await _start(ctx, "flaky", keep_alive=True)
    monkeypatch.setattr(process_tools, "_unit_state", AsyncMock(return_value=GONE))
    repo = BgJobsRepository(ctx.db)
    send, (p1, p2) = _owner_alert()
    with p1, p2:
        for _ in range(5):
            await poll_bg_jobs(ctx)
        assert len(ws) == process_tools._KEEP_ALIVE_MAX_STARTS  # 1 start + 2 restarts
        parked = await repo.pending_revives()
        assert [(r["name"], r["revive_attempts"]) for r in parked] == [("flaky", 1)]
        assert await repo.get_running_by_name("flaky") is None
        send.assert_not_awaited()                               # not yet — retrying
        for _ in range(len(process_tools._KEEP_ALIVE_RETRY_DELAYS)):
            await _make_due(ctx)
            await poll_bg_jobs(ctx)                             # retry starts it
            await poll_bg_jobs(ctx)                             # ...it dies, re-parked
        for _ in range(3):
            await poll_bg_jobs(ctx)
    retries = len(process_tools._KEEP_ALIVE_RETRY_DELAYS)
    assert len(ws) == process_tools._KEEP_ALIVE_MAX_STARTS + retries
    assert await repo.get_running_by_name("flaky") is None
    assert await repo.pending_revives() == []
    send.assert_awaited_once()
    text = send.await_args.kwargs["payload"]["text"]
    assert "flaky keeps dying" in text and "Traceback: boom" in text


async def test_failed_restart_retries_later_instead_of_giving_up(ctx, ws, monkeypatch):
    """2026-10-23 power cut: frigate-watchd revived at boot, died because
    Frigate was still starting, and the immediate restart failed — the
    watcher used to give up there for good."""
    await _start(ctx, "watchd", keep_alive=True)
    monkeypatch.setattr(process_tools, "_unit_state", AsyncMock(return_value=GONE))
    real_spawn = process_tools._spawn_systemd

    async def failing_spawn(*a, **kw):
        raise process_tools._SpawnError("process exited immediately")

    monkeypatch.setattr(process_tools, "_spawn_systemd", failing_spawn)
    repo = BgJobsRepository(ctx.db)
    send, (p1, p2) = _owner_alert()
    with p1, p2:
        await poll_bg_jobs(ctx)                    # dies; restart fails → parked
        assert [r["revive_attempts"] for r in await repo.pending_revives()] == [1]
        await poll_bg_jobs(ctx)                    # not due yet: nothing happens
        assert len(ws) == 1
        monkeypatch.setattr(process_tools, "_spawn_systemd", real_spawn)
        monkeypatch.setattr(process_tools, "_unit_state",
                            AsyncMock(return_value={"LoadState": "loaded",
                                                    "ActiveState": "active"}))
        await _make_due(ctx)
        await poll_bg_jobs(ctx)                    # dependency is up now
    row = await repo.get_running_by_name("watchd")
    assert row is not None and row["keep_alive"] == 1
    assert await repo.pending_revives() == []
    send.assert_not_awaited()


async def test_failed_restarts_exhaust_retries_then_alert(ctx, ws, monkeypatch):
    await _start(ctx, "dead", keep_alive=True)
    monkeypatch.setattr(process_tools, "_unit_state", AsyncMock(return_value=GONE))

    async def failing_spawn(*a, **kw):
        raise process_tools._SpawnError("process exited immediately")

    monkeypatch.setattr(process_tools, "_spawn_systemd", failing_spawn)
    repo = BgJobsRepository(ctx.db)
    send, (p1, p2) = _owner_alert()
    with p1, p2:
        await poll_bg_jobs(ctx)
        for _ in range(len(process_tools._KEEP_ALIVE_RETRY_DELAYS)):
            send.assert_not_awaited()
            await _make_due(ctx)
            await poll_bg_jobs(ctx)
    assert await repo.pending_revives() == []
    send.assert_awaited_once()
    text = send.await_args.kwargs["payload"]["text"]
    assert "3 delayed restarts failed" in text and "stopped restarting" in text


async def test_bg_stop_cancels_pending_retry(ctx, ws, monkeypatch):
    await _start(ctx, "parked", keep_alive=True)
    monkeypatch.setattr(process_tools, "_unit_state", AsyncMock(return_value=GONE))

    async def failing_spawn(*a, **kw):
        raise process_tools._SpawnError("nope")

    monkeypatch.setattr(process_tools, "_spawn_systemd", failing_spawn)
    await poll_bg_jobs(ctx)
    status = await _tools(ctx)["bg_status"].handler()
    assert "restart pending" in status
    out = await _tools(ctx)["bg_stop"].handler(name="parked")
    assert "restart cancelled" in out
    await _make_due(ctx)
    await poll_bg_jobs(ctx)
    assert len(ws) == 1


async def test_restart_preserves_keep_alive_and_wake_conflict(ctx, ws):
    await _start(ctx, "svc2", keep_alive=True)
    await _tools(ctx)["bg_restart"].handler(name="svc2")
    row = await BgJobsRepository(ctx.db).get_running_by_name("svc2")
    assert row["keep_alive"] == 1
    err = await _start(ctx, "both", keep_alive=True, wake=True)
    assert err.startswith("Error:") and "Pick one" in err
