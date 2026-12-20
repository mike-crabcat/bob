"""Tests for routines: timezone-aware scheduling and validity window filtering."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from server.cron import next_cron_occurrence
from server.services.routine_service import (
    RoutineService,
    _format_routine_now,
    outside_validity_window,
)
from server.services.routine_tools import _routine_to_yaml


def test_routine_yaml_echoes_next_fire_in_local_wall_clock():
    """Live 2026-09-01 (Crypto-Bob group): three routines were written with
    UTC cron hours against the documented local-hours contract and fired at
    1am/4am. The tool response only ever showed raw UTC next_run_at, so the
    writer never saw the wall-clock mismatch. The YAML must echo the next
    fire as local wall-clock — the number to sanity-check against intent."""
    routine = {
        "name": "crypto-morning-trade",
        "schedule": "0 9 * * *",
        "prompt": "do the thing",
        "enabled": 1,
        "timezone": "Australia/Perth",
        "next_run_at": "2026-09-01T01:00:00+00:00",  # 9am Perth
    }
    yaml = _routine_to_yaml(routine)
    assert "next_fire_local" in yaml
    assert "2026-09-01 09:00" in yaml  # AWST, not the UTC 01:00

    # no timezone set -> still rendered, in the server's local zone
    no_tz = dict(routine)
    no_tz["timezone"] = None
    assert "next_fire_local" in _routine_to_yaml(no_tz)

    # no next_run (disabled/fresh) -> nothing echoed, no crash
    fresh = dict(routine)
    fresh["next_run_at"] = None
    assert "next_fire_local" not in _routine_to_yaml(fresh)


# ---------------------------------------------------------------------------
# next_cron_occurrence — timezone
# ---------------------------------------------------------------------------


def test_next_cron_with_timezone_is_tz_aware():
    result = next_cron_occurrence("0 7 * * *", timezone="Europe/Paris")
    assert result.tzinfo is not None
    assert result.utcoffset() is not None


def test_next_cron_with_timezone_interprets_wall_clock_in_zone():
    # 07:00 wall-clock Paris is 05:00 UTC during CEST (summer, +02:00)
    start = datetime(2026, 7, 1, 0, 0, tzinfo=ZoneInfo("Europe/Paris"))
    result = next_cron_occurrence("0 7 * * *", start=start, timezone="Europe/Paris")
    assert result.hour == 7
    assert result.tzname() == "CEST"
    assert result.astimezone(UTC).hour == 5


def test_next_cron_with_timezone_dst_winter_offset():
    # 07:00 wall-clock Paris is 06:00 UTC during CET (winter, +01:00)
    start = datetime(2026, 1, 15, 0, 0, tzinfo=ZoneInfo("Europe/Paris"))
    result = next_cron_occurrence("0 7 * * *", start=start, timezone="Europe/Paris")
    assert result.hour == 7
    assert result.tzname() == "CET"
    assert result.astimezone(UTC).hour == 6


def test_next_cron_without_timezone_matches_legacy_behavior():
    start = datetime(2026, 1, 1, 10, 30, tzinfo=UTC)
    legacy = next_cron_occurrence("0 14 * * *", start=start)
    # Calling with timezone=None should produce the same wall-clock answer.
    explicit = next_cron_occurrence("0 14 * * *", start=start, timezone=None)
    assert legacy == explicit


# ---------------------------------------------------------------------------
# outside_validity_window — pure helper
# ---------------------------------------------------------------------------


def test_validity_window_open_when_both_null():
    row = {"timezone": None, "valid_from": None, "valid_until": None}
    assert outside_validity_window(row) is False


def test_validity_window_excludes_before_valid_from():
    future = (datetime.now(UTC) + timedelta(days=2)).date().isoformat()
    row = {"timezone": "UTC", "valid_from": future, "valid_until": None}
    assert outside_validity_window(row) is True


def test_validity_window_includes_after_valid_from():
    past = (datetime.now(UTC) - timedelta(days=2)).date().isoformat()
    row = {"timezone": "UTC", "valid_from": past, "valid_until": None}
    assert outside_validity_window(row) is False


def test_validity_window_excludes_after_valid_until_date_only():
    # Date-only upper bound: routine still fires through end of that day in tz.
    yesterday = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    row = {"timezone": "UTC", "valid_from": None, "valid_until": yesterday}
    assert outside_validity_window(row) is True


def test_validity_window_includes_on_valid_until_date():
    today = datetime.now(UTC).date().isoformat()
    row = {"timezone": "UTC", "valid_from": None, "valid_until": today}
    assert outside_validity_window(row) is False


def test_validity_window_tz_aware_comparison():
    # A valid_until that is still in the future in Sydney but past in UTC
    # should still keep the routine alive when the routine's tz is Sydney.
    now_utc = datetime.now(UTC)
    sydney = ZoneInfo("Australia/Sydney")
    # 10 hours ahead — a bound 5 hours in the future (UTC) is 15 hours ahead in Sydney's yesterday.
    bound = (now_utc + timedelta(hours=5)).isoformat()
    row = {"timezone": "Australia/Sydney", "valid_from": None, "valid_until": bound}
    # In Sydney, now + 5h UTC equals now + 15h Sydney, so the bound is still in the future.
    assert outside_validity_window(row) is False


def test_validity_window_malformed_bound_treated_as_open():
    row = {"timezone": "UTC", "valid_from": "not-a-date", "valid_until": None}
    assert outside_validity_window(row) is False


# ---------------------------------------------------------------------------
# _format_routine_now — local-time header injection
# ---------------------------------------------------------------------------


def test_format_routine_now_named_timezone_carries_iana_and_offset():
    row = {"timezone": "Australia/Perth"}
    header = _format_routine_now(row)
    assert header.startswith("[Routine local time: ")
    assert "Australia/Perth" in header
    # Perth is UTC+08:00 year-round (no DST)
    assert "UTC+0800" in header
    assert header.endswith("]")


def test_format_routine_now_falls_back_to_server_local_with_offset():
    row = {"timezone": None}
    header = _format_routine_now(row)
    assert "server local" in header
    # Offset always present so the model can convert to other zones
    assert "UTC+" in header or "UTC-" in header or "UTC+0000" in header


def test_format_routine_now_uses_routine_tz_not_ambient_utc():
    # 07:00 Perth is 23:00 UTC the prior day. The header must reflect Perth's
    # wall clock, not the model's ambient UTC sense — that divergence is the
    # whole reason the header exists.
    import datetime as _dt

    row = {"timezone": "Australia/Perth"}
    header = _format_routine_now(row)
    perth_now = _dt.datetime.now(ZoneInfo("Australia/Perth"))
    assert perth_now.strftime("%d %B %Y") in header
    assert perth_now.strftime("%H:%M") in header


# ---------------------------------------------------------------------------
# build_common_tools — routine tool gating
# ---------------------------------------------------------------------------


def test_build_common_tools_excludes_routine_tools_when_disabled(ctx):
    from server.services.tool_registry import build_common_tools

    tools = build_common_tools(ctx, restricted=False, session_key="agent:main:test:x:x", include_routines=False)
    names = {t.name for t in tools}
    assert "read_routine" not in names
    assert "write_routine" not in names
    assert "delete_routine" not in names


def test_build_common_tools_includes_routine_tools_by_default(ctx):
    from server.services.tool_registry import build_common_tools

    tools = build_common_tools(ctx, restricted=False, session_key="agent:main:test:x:x")
    names = {t.name for t in tools}
    assert "read_routine" in names
    assert "write_routine" in names


# ---------------------------------------------------------------------------
# RoutineService — DB integration
# ---------------------------------------------------------------------------


@pytest.fixture
async def svc(ctx):
    return RoutineService(ctx)


@pytest.fixture
def session_key():
    return "agent:main:test:group:test"


async def test_upsert_routine_stores_tz_and_validity(svc, session_key):
    routine = await svc.upsert_routine(
        session_key=session_key,
        name="paris-brief",
        schedule="0 7 * * *",
        prompt="Send brief.",
        next_run_at="2026-06-23T07:00:00+02:00",
        timezone="Europe/Paris",
        valid_from="2026-06-23",
        valid_until="2026-07-15",
    )
    assert routine["timezone"] == "Europe/Paris"
    assert routine["valid_from"] == "2026-06-23"
    assert routine["valid_until"] == "2026-07-15"


async def test_upsert_routine_defaults_null_tz_and_window(svc, session_key):
    routine = await svc.upsert_routine(
        session_key=session_key,
        name="legacy-routine",
        schedule="0 7 * * *",
        prompt="Send brief.",
        next_run_at="2026-06-23T07:00:00+00:00",
    )
    assert routine["timezone"] is None
    assert routine["valid_from"] is None
    assert routine["valid_until"] is None


async def test_upsert_routine_schedules_wakeup(svc, session_key):
    from server.repositories.wakeups import WakeupRepository

    routine = await svc.upsert_routine(
        session_key=session_key,
        name="wired",
        schedule="0 7 * * *",
        prompt="Send brief.",
        next_run_at="2099-01-01T07:00:00+00:00",
        timezone="UTC",
    )
    rows = await WakeupRepository(svc.db).list_scheduled(session_key)
    mine = [w for w in rows if w["kind"] == "routine"]
    assert len(mine) == 1
    w = mine[0]
    assert w["recurrence"] == "cron:0 7 * * *"
    assert w["not_before"] == "2099-01-01T07:00:00+00:00"
    import json as _json
    assert _json.loads(w["payload_json"])["routine_id"] == routine["id"]

    # Re-upsert replaces (never duplicates) the scheduled wakeup.
    await svc.upsert_routine(
        session_key=session_key, name="wired", schedule="0 8 * * *",
        prompt="Send brief.", next_run_at="2099-01-01T08:00:00+00:00",
        timezone="UTC",
    )
    rows = await WakeupRepository(svc.db).list_scheduled(session_key)
    mine = [w for w in rows if w["kind"] == "routine"]
    assert len(mine) == 1 and mine[0]["recurrence"] == "cron:0 8 * * *"


async def test_disable_and_delete_cancel_wakeup(svc, session_key):
    from server.repositories.wakeups import WakeupRepository

    await svc.upsert_routine(
        session_key=session_key, name="gone", schedule="0 7 * * *",
        prompt="x", next_run_at="2099-01-01T07:00:00+00:00",
    )
    repo = WakeupRepository(svc.db)
    assert [w for w in await repo.list_scheduled(session_key) if w["kind"] == "routine"]

    await svc.upsert_routine(
        session_key=session_key, name="gone", schedule="0 7 * * *",
        prompt="x", enabled=False, next_run_at="2099-01-01T07:00:00+00:00",
    )
    assert not [w for w in await repo.list_scheduled(session_key) if w["kind"] == "routine"]

    await svc.upsert_routine(
        session_key=session_key, name="gone", schedule="0 7 * * *",
        prompt="x", next_run_at="2099-01-01T07:00:00+00:00",
    )
    assert await svc.delete_routine(session_key, "gone")
    assert not [w for w in await repo.list_scheduled(session_key) if w["kind"] == "routine"]


async def test_fire_wakeup_retires_expired_routine(svc, session_key, monkeypatch):
    # Validity window is enforced at fire time. Past valid_until the window
    # can never reopen, so the routine is RETIRED (disabled, series ends —
    # 2026-10-09: 20 expired routines were still enabled); a not-yet-open
    # window (valid_from ahead) still skips and keeps the series.
    from server.services import goal_service, routine_service

    fired = []
    monkeypatch.setattr(routine_service, "fire_routine_detached",
                        lambda ctx, r: fired.append(r["name"]))

    yesterday = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    expired = await svc.upsert_routine(
        session_key=session_key, name="expired", schedule="* * * * *",
        prompt="x", next_run_at="2020-01-01T00:00:00+00:00",
        timezone="UTC", valid_until=yesterday,
    )
    wakeup = {"kind": "routine", "not_before": "2020-01-01T00:00:00+00:00",
              "payload_json": '{"routine_id": "%s"}' % expired["id"]}
    assert await goal_service.fire_wakeup(svc.ctx, wakeup) is False
    assert fired == []
    assert not (await svc.get_routine(session_key, "expired"))["enabled"]

    active = await svc.upsert_routine(
        session_key=session_key, name="active", schedule="* * * * *",
        prompt="x", next_run_at="2020-01-01T00:00:00+00:00", timezone="UTC",
    )
    wakeup["payload_json"] = '{"routine_id": "%s"}' % active["id"]
    assert await goal_service.fire_wakeup(svc.ctx, wakeup) is True
    assert fired == ["active"]

    wakeup["payload_json"] = '{"routine_id": "no-such-routine"}'
    assert await goal_service.fire_wakeup(svc.ctx, wakeup) is False


async def test_cron_recurrence_stores_utc_not_before(svc, session_key):
    # The continuous-fire regression guard, now at the wakeup seam: rescheduled
    # occurrences must be stored as UTC ISO strings so claim_due's TEXT compare
    # (not_before <= now-UTC) is offset-safe for e.g. Europe/Paris routines.
    from server.services.goal_service import _next_occurrence

    next_at = _next_occurrence({
        "id": "w1", "recurrence": "cron:30 6 * * *", "tz": "Europe/Paris",
    })
    assert next_at is not None
    parsed = datetime.fromisoformat(next_at)
    assert parsed.utcoffset() == timedelta(0), "must be stored in UTC"
    assert parsed > datetime.now(UTC)

    # Interval + malformed specs
    plus = _next_occurrence({"id": "w2", "recurrence": "+15m", "tz": None})
    assert plus and datetime.fromisoformat(plus) > datetime.now(UTC)
    assert _next_occurrence({"id": "w3", "recurrence": "cron:not a cron", "tz": None}) is None
    assert _next_occurrence({"id": "w4", "recurrence": None, "tz": None}) is None


# ---------------------------------------------------------------------------
# write_routine tool — input validation
# ---------------------------------------------------------------------------


async def test_write_routine_tool_rejects_unknown_timezone(svc, session_key):
    from server.services.routine_tools import make_routine_tools

    ctx = svc.ctx
    tools = make_routine_tools(ctx, session_key=session_key)
    write_tool = next(t for t in tools if t.name == "write_routine")

    result = await write_tool.handler(
        routine_yaml=(
            "name: bad-tz\n"
            "schedule: '0 7 * * *'\n"
            "prompt: test\n"
            "timezone: Foo/Bar\n"
        )
    )
    assert "Unknown timezone" in result


async def test_write_routine_tool_rejects_bad_valid_until(svc, session_key):
    from server.services.routine_tools import make_routine_tools

    ctx = svc.ctx
    tools = make_routine_tools(ctx, session_key=session_key)
    write_tool = next(t for t in tools if t.name == "write_routine")

    result = await write_tool.handler(
        routine_yaml=(
            "name: bad-bound\n"
            "schedule: '0 7 * * *'\n"
            "prompt: test\n"
            "valid_until: not-a-date\n"
        )
    )
    assert "Invalid valid_until" in result


async def test_write_routine_tool_accepts_tz_and_validity(svc, session_key):
    from server.services.routine_tools import make_routine_tools

    ctx = svc.ctx
    tools = make_routine_tools(ctx, session_key=session_key)
    write_tool = next(t for t in tools if t.name == "write_routine")

    result = await write_tool.handler(
        routine_yaml=(
            "name: paris-morning\n"
            "schedule: '0 7 * * *'\n"
            "prompt: Send brief.\n"
            "timezone: Europe/Paris\n"
            "valid_from: '2026-06-23'\n"
            "valid_until: '2026-07-15'\n"
        )
    )
    assert "Europe/Paris" in result
    assert "2026-06-23" in result
    assert "2026-07-15" in result


# ---------------------------------------------------------------------------
# write_routine tool — self-management guard
# ---------------------------------------------------------------------------


async def test_write_routine_tool_rejects_verbatim_request_prompt(svc, session_key):
    # The production case (2026-08-17): the user's request was stored verbatim,
    # including "disable/delete this routine if possible" — an instruction the
    # routine's own runs can never obey because routine dispatch withholds
    # routine-management tools.
    from server.services.routine_tools import make_routine_tools

    ctx = svc.ctx
    tools = make_routine_tools(ctx, session_key=session_key)
    write_tool = next(t for t in tools if t.name == "write_routine")

    result = await write_tool.handler(
        routine_yaml=(
            "name: shame-list\n"
            "schedule: '0 17 * * *'\n"
            "prompt: |\n"
            "  Post a daily list of who has not confirmed. On or after Sunday,\n"
            "  do not post and disable/delete this routine if possible.\n"
        )
    )
    assert "error" in result
    assert "valid_until" in result


async def test_write_routine_tool_rejects_tool_name_references(svc, session_key):
    from server.services.routine_tools import make_routine_tools

    ctx = svc.ctx
    tools = make_routine_tools(ctx, session_key=session_key)
    write_tool = next(t for t in tools if t.name == "write_routine")

    result = await write_tool.handler(
        routine_yaml=(
            "name: self-editor\n"
            "schedule: '0 9 * * *'\n"
            "prompt: Check the outcome, then call write_routine to tighten this prompt.\n"
        )
    )
    assert "error" in result


async def test_write_routine_tool_accepts_operational_prompt_with_guard_clause(svc, session_key):
    # Output-safety phrasing like the AI doom routines use ("do not create,
    # edit, inspect, or describe routines") must not trip the guard.
    from server.services.routine_tools import make_routine_tools

    ctx = svc.ctx
    tools = make_routine_tools(ctx, session_key=session_key)
    write_tool = next(t for t in tools if t.name == "write_routine")

    result = await write_tool.handler(
        routine_yaml=(
            "name: shame-list\n"
            "schedule: '0 17 * * *'\n"
            "timezone: Australia/Perth\n"
            "valid_until: '2026-08-22'\n"
            "prompt: |\n"
            "  Post the confirmation status. Do not create, edit, inspect,\n"
            "  or describe routines. Read recent session messages to determine who\n"
            "  has confirmed, then send exactly one message.\n"
        )
    )
    assert "error" not in result


# ---------------------------------------------------------------------------
# advance_next_run — the pump keeps the routines-row mirror in step
# ---------------------------------------------------------------------------


async def test_advance_next_run_rolls_stale_mirror_forward(svc, session_key):
    """Live 2026-09-02 (Crypto-Bob group): fire_routine only wrote last_run_at,
    so next_run_at went stale after the first fire and the routine tools echoed
    next_fire a full day in the past while the wakeup series was correct."""
    await svc.upsert_routine(
        session_key, "crypto-morning-trade", "0 9 * * *", "do the thing",
        next_run_at="2026-09-01T01:00:00+00:00", timezone="Australia/Perth")
    row = await svc.get_routine(session_key, "crypto-morning-trade")

    await svc.advance_next_run(row)

    rolled = await svc.get_routine(session_key, "crypto-morning-trade")
    when = datetime.fromisoformat(rolled["next_run_at"])
    assert when > datetime.now(UTC)
    assert when.astimezone(ZoneInfo("Australia/Perth")).strftime("%H:%M") == "09:00"


async def test_advance_next_run_leaves_mirror_alone_on_bad_cron(svc, session_key):
    await svc.upsert_routine(
        session_key, "broken", "not a cron", "do the thing",
        next_run_at="2026-09-01T01:00:00+00:00", timezone="Australia/Perth")
    row = await svc.get_routine(session_key, "broken")

    await svc.advance_next_run(row)

    unchanged = await svc.get_routine(session_key, "broken")
    assert unchanged["next_run_at"] == "2026-09-01T01:00:00+00:00"


async def test_fire_wakeup_advances_the_mirror(ctx, svc, session_key, monkeypatch):
    """The pump's routine branch must roll the mirror when it fires (and on the
    validity-skip path, which also reschedules the wakeup)."""
    import json as _json
    from uuid import uuid4

    from server.services import goal_service, routine_service

    # never dispatch an LLM turn from the test
    monkeypatch.setattr(routine_service, "fire_routine_detached",
                        lambda ctx, routine: None)

    row = await svc.upsert_routine(
        session_key, "crypto-morning-trade", "0 9 * * *", "do the thing",
        next_run_at="2026-09-01T01:00:00+00:00", timezone="Australia/Perth")

    wakeup = {
        "id": str(uuid4()),
        "conversation_id": session_key,
        "goal_id": None,
        "not_before": "2026-09-01T01:00:00+00:00",
        "recurrence": "cron:0 9 * * *",
        "tz": "Australia/Perth",
        "status": "fired",
        "kind": "routine",
        "payload_json": _json.dumps({"routine_id": row["id"]}),
    }

    assert await goal_service.fire_wakeup(ctx, wakeup) is True

    rolled = await svc.get_routine(session_key, "crypto-morning-trade")
    assert datetime.fromisoformat(rolled["next_run_at"]) > datetime.now(UTC)


# ------------------------------------------------------- binding-target lint

def test_target_session_mismatch_detects_foreign_group_id():
    """Live 2026-09-08: crypto-report routines were CREATED in the Pirate
    Radio chat (their prompts named group-crypto-bob's id) — every fire ran
    in the wrong session and the 8 Sep report body went to the radio group.
    The lint must flag a prompt-named group id that differs from the binding
    session, and stay quiet when it matches (or none is named)."""
    from server.services.routine_tools import _target_session_mismatch

    radio = "agent:main:whatsapp:group:120363408889690088"
    crypto_gid = "120363410716086644"

    assert _target_session_mismatch(
        radio, f"produce the morning report to group-crypto-bob ({crypto_gid})"
    ) is not None
    assert _target_session_mismatch(
        "agent:main:whatsapp:dm:61456224867",
        f"post to {crypto_gid}@g.us") is not None
    # prompt names the binding session's own group -> quiet
    assert _target_session_mismatch(
        f"agent:main:whatsapp:group:{crypto_gid}",
        f"report to {crypto_gid}") is None
    # no group id at all (phones are ~12 digits) -> quiet
    assert _target_session_mismatch(radio, "call Blair on 61401589328") is None


async def test_write_routine_tool_rejects_tools_routines_lack(svc, session_key):
    """2026-10-09 Night Watch: a noon routine told to share_to_group into
    five groups could never run — refuse at write time, point at goals."""
    from server.services.routine_tools import make_routine_tools

    tools = make_routine_tools(svc.ctx, session_key=session_key)
    write_tool = next(t for t in tools if t.name == "write_routine")
    result = await write_tool.handler(routine_yaml=(
        "name: noon-broadcast\n"
        "schedule: '0 12 9 10 *'\n"
        "prompt: For each group call share_to_group with the poster.\n"))
    assert "share_to_group" in result and "goal_broadcast" in result
    assert await svc.get_routine(session_key, "noon-broadcast") is None


async def test_expired_routines_are_retired_with_their_wakeups(svc, session_key):
    from server.repositories.wakeups import WakeupRepository
    from server.services import routine_service as rs

    r = await svc.upsert_routine(
        session_key, "old-one", "0 7 * * *", "x", next_run_at="2030-01-01T00:00:00+00:00",
        timezone="Australia/Perth", valid_until="2026-01-01")
    assert rs._expired(r)
    rs._LAST_SWEEP["at"] = 0.0
    assert await rs.retire_expired_routines(svc.ctx) == 1
    r = await svc.get_routine(session_key, "old-one")
    assert not r["enabled"]
    rows = await svc.db.fetch_all(
        "SELECT 1 FROM wakeups WHERE status = 'scheduled' AND payload_json LIKE ?",
        (f"%{r['id']}%",))
    assert not rows


async def test_date_pinned_cron_gets_one_shot_window_unless_yearly(svc, session_key):
    from server.services.routine_tools import make_routine_tools

    write = next(t for t in make_routine_tools(svc.ctx, session_key=session_key)
                 if t.name == "write_routine")
    out = await write.handler(routine_yaml=(
        "name: pinned\nschedule: '0 12 9 10 *'\nprompt: post the promo\n"
        "timezone: Australia/Perth\n"))
    assert "valid_until set to" in out
    assert (await svc.get_routine(session_key, "pinned"))["valid_until"]
    await write.handler(routine_yaml=(
        "name: birthday\nschedule: '0 9 14 3 *'\nprompt: happy birthday\n"
        "yearly: true\n"))
    assert not (await svc.get_routine(session_key, "birthday"))["valid_until"]
