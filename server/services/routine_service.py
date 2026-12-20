"""Routines: definition CRUD + firing.

Scheduling rides the unified wakeups mechanism (Bob3): each enabled routine
has one scheduled wakeup row (kind='routine', recurrence='cron:<expr>').
The wakeup pump claims due rows and calls fire_routine(); CRUD here keeps
the wakeup in sync. The legacy RoutineSchedulerTask is gone.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from server.services.base import BaseService

logger = logging.getLogger(__name__)

# Wall-clock budget for one routine dispatch (LLM iterations + tool rounds).
# Routines are background bulletins, not work sessions — if a routine can't
# do its job in five minutes, the fix is a better-scoped routine prompt (or a
# background task it polls next run), not a longer turn.
# (120s → 300s 2026-09-29, Mike: the 07:00 crypto report with 10 charts
# truncated every morning at the wall — dust sweep never reached.)
ROUTINE_WALL_CLOCK_SECONDS = 300.0

# A routine whose prompt asks for delivery to its channel ("send the charts
# to this channel", "publish the brief to the group"). Gates the report-first
# prompt suffix and the cutoff rescue — session-only routines ("log X, don't
# post") keep their silent-by-design outcome.
_ROUTINE_DELIVERY_INTENT_RE = re.compile(
    r"\b(send|post|share|deliver|publish|notify|message|report)\b"
    r"[^.]{0,100}\b(channel|chat|group|whatsapp)\b"
    r"|\b(channel|chat|group|whatsapp)\b"
    r"[^.]{0,100}\b(send|post|share|deliver|publish|notify|message)\b",
    re.IGNORECASE)

# Report-first contract appended to delivery-intent routine prompts
# (2026-09-14 crypto-report incident: the turn burned its whole budget
# diagnosing a broken chart CLI and the report never went out).
_ROUTINE_DELIVERY_SUFFIX = (
    "\n\nDelivery contract: the report goes out before the diagnosis. If a "
    "step fails or runs slow, send the report with whatever you have and "
    "note the failure inside the sent message — investigate only if budget "
    "clearly remains. An undelivered report is a failed run; a partial "
    "delivered report is not.")

_ROUTINE_COLUMNS = (
    "id, session_key, name, schedule, prompt, enabled, next_run_at, last_run_at, "
    "timezone, valid_from, valid_until, created_at, updated_at"
)


def _routine_tz(row: dict[str, Any]) -> ZoneInfo:
    """Resolve a routine's timezone, falling back to server local."""
    name = row.get("timezone")
    if name:
        return ZoneInfo(name)
    return datetime.now().astimezone().tzinfo  # type: ignore[return-value]


def _parse_bound(value: str, tz: ZoneInfo) -> datetime | None:
    """Parse a validity bound into a tz-aware datetime.

    Naive datetimes (including date-only strings) are localized to `tz`. Malformed
    input returns None so callers can treat the bound as open rather than dropping
    the routine silently.
    """
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed


def _format_routine_now(row: dict[str, Any]) -> str:
    """Format the current wall-clock time in the routine's timezone.

    Injected into the routine prompt at dispatch time so the LLM has an
    unambiguous local-time anchor. Without it, the model defaults to its
    UTC sense of "today," which is a day behind when the routine's tz is
    far east of UTC (e.g. 07:00 Australia/Perth = 23:00 UTC the prior day).
    The UTC offset is included so the model can convert to other zones itself.
    """
    tz = _routine_tz(row)
    now_local = datetime.now(tz)
    offset = now_local.strftime("%z")  # e.g. +0800
    configured = row.get("timezone")
    tz_label = f"{configured} (UTC{offset})" if configured else f"server local (UTC{offset})"
    return f"[Routine local time: {now_local.strftime('%A %d %B %Y, %H:%M')} {tz_label}]"


def outside_validity_window(row: dict[str, Any]) -> bool:
    """True if 'now' in the routine's tz falls outside [valid_from, valid_until].

    Bounds are inclusive. Date-only upper bounds extend to end-of-day in the
    routine's tz so the routine still fires on that date.
    """
    tz = _routine_tz(row)
    now_local = datetime.now(tz)

    valid_from = row.get("valid_from")
    if valid_from:
        bound = _parse_bound(valid_from, tz)
        if bound is not None and now_local < bound:
            return True

    valid_until = row.get("valid_until")
    if valid_until:
        bound = _parse_bound(valid_until, tz)
        if bound is not None:
            if "T" not in valid_until:
                bound = bound + timedelta(days=1)
            if now_local >= bound:
                return True

    return False


def _expired(row: dict[str, Any]) -> bool:
    """Past valid_until (in the routine's tz) — the window can never reopen."""
    valid_until = row.get("valid_until")
    if not valid_until:
        return False
    tz = _routine_tz(row)
    bound = _parse_bound(str(valid_until), tz)
    if bound is None:
        return False
    if "T" not in str(valid_until) and " " not in str(valid_until).strip():
        bound = bound + timedelta(days=1)
    return datetime.now(tz) >= bound


_LAST_SWEEP: dict[str, float] = {"at": 0.0}


async def retire_expired_routines(ctx: Any, *, min_interval_s: float = 3600) -> int:
    """Disable enabled routines whose valid_until has passed (and cancel
    their wakeups) — 2026-10-09: 20 expired routines were still enabled,
    their series waking only to be skipped. Throttled; returns count."""
    import time
    now = time.monotonic()
    if _LAST_SWEEP["at"] and now - _LAST_SWEEP["at"] < min_interval_s:
        return 0
    _LAST_SWEEP["at"] = now
    svc = RoutineService(ctx)
    rows = await ctx.db.fetch_all(
        f"SELECT {_ROUTINE_COLUMNS} FROM routines "
        "WHERE enabled = 1 AND valid_until IS NOT NULL AND valid_until != ''")
    n = 0
    for row in rows or []:
        r = dict(row)
        if _expired(r):
            await svc.set_enabled(r, False)
            n += 1
    if n:
        logger.info("routines: retired %d expired routine(s)", n)
    return n


class RoutineService(BaseService):
    async def set_enabled(self, routine: dict[str, Any], enabled: bool) -> None:
        """Flip enabled and keep the wakeup series in step."""
        now = datetime.now().astimezone().isoformat()
        await self.db.execute(
            "UPDATE routines SET enabled = ?, updated_at = ? WHERE id = ?",
            (int(enabled), now, routine["id"]))
        fresh = await self.get_by_id(routine["id"])
        if fresh:
            await self._sync_wakeup(fresh)

    async def list_routines(self, session_key: str) -> list[dict[str, Any]]:
        rows = await self.db.fetch_all(
            f"SELECT {_ROUTINE_COLUMNS} FROM routines WHERE session_key = ? ORDER BY name",
            (session_key,),
        )
        return [dict(r) for r in rows] if rows else []

    async def get_routine(self, session_key: str, name: str) -> dict[str, Any] | None:
        row = await self.db.fetch_one(
            f"SELECT {_ROUTINE_COLUMNS} FROM routines WHERE session_key = ? AND name = ?",
            (session_key, name),
        )
        return dict(row) if row else None

    async def upsert_routine(
        self,
        session_key: str,
        name: str,
        schedule: str,
        prompt: str,
        enabled: bool = True,
        next_run_at: str | None = None,
        *,
        timezone: str | None = None,
        valid_from: str | None = None,
        valid_until: str | None = None,
    ) -> dict[str, Any]:
        existing = await self.get_routine(session_key, name)
        now = datetime.now().astimezone().isoformat()

        if existing:
            await self.db.execute(
                "UPDATE routines SET schedule = ?, prompt = ?, enabled = ?, next_run_at = ?, "
                "timezone = ?, valid_from = ?, valid_until = ?, updated_at = ? "
                "WHERE session_key = ? AND name = ?",
                (schedule, prompt, int(enabled), next_run_at, timezone, valid_from, valid_until, now, session_key, name),
            )
        else:
            await self.db.execute(
                "INSERT INTO routines (id, session_key, name, schedule, prompt, enabled, next_run_at, "
                "timezone, valid_from, valid_until, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), session_key, name, schedule, prompt, int(enabled), next_run_at,
                 timezone, valid_from, valid_until, now, now),
            )

        result = await self.get_routine(session_key, name)
        assert result is not None
        await self._sync_wakeup(result)
        return result

    async def _sync_wakeup(self, routine: dict[str, Any]) -> None:
        """Keep exactly one scheduled routine-wakeup per enabled routine."""
        from server.repositories.wakeups import WakeupRepository

        repo = WakeupRepository(self.db)
        await repo.cancel_for_routine(routine["id"])
        if routine["enabled"] and routine.get("next_run_at"):
            await repo.schedule(
                conversation_id=routine["session_key"],
                not_before=routine["next_run_at"],
                recurrence=f"cron:{routine['schedule']}",
                tz=routine.get("timezone"),
                kind="routine",
                payload={"routine_id": routine["id"]},
            )

    async def delete_routine(self, session_key: str, name: str) -> bool:
        existing = await self.get_routine(session_key, name)
        count = await self.db.execute(
            "DELETE FROM routines WHERE session_key = ? AND name = ?",
            (session_key, name),
        )
        if existing:
            from server.repositories.wakeups import WakeupRepository
            await WakeupRepository(self.db).cancel_for_routine(existing["id"])
        return count > 0

    async def get_by_id(self, routine_id: str) -> dict[str, Any] | None:
        row = await self.db.fetch_one(
            f"SELECT {_ROUTINE_COLUMNS} FROM routines WHERE id = ?", (routine_id,)
        )
        return dict(row) if row else None

    async def mark_run(self, routine_id: str) -> None:
        """Record last_run_at on a routine already claimed via claim()."""
        now = datetime.now().astimezone().isoformat()
        await self.db.execute(
            "UPDATE routines SET last_run_at = ?, updated_at = ? WHERE id = ?",
            (now, now, routine_id),
        )

    async def advance_next_run(self, routine: dict[str, Any]) -> None:
        """Roll the routines-row next_run_at to the next cron occurrence.

        The wakeups table owns the real schedule — pump_due_wakeups reschedules
        the next wakeup from now at fire time — but nothing advanced this row,
        and it is what read_routine/write_routine echo as next_fire. A stale
        mirror showed the model 'next_fire' in the past while the real wakeup
        was correctly scheduled (2026-09-02 crypto group: next_fire read
        yesterday's 9am; date arithmetic followed it astray). Computed the
        same way as the pump's _next_occurrence (from now, routine tz) so the
        mirror tracks the series."""
        from server.cron import next_cron_occurrence

        try:
            next_at = next_cron_occurrence(
                routine["schedule"], timezone=routine.get("timezone") or None)
        except (ValueError, TypeError):
            logger.warning(
                "routine %s: cannot advance next_run_at (schedule=%r)",
                routine.get("name"), routine.get("schedule"))
            return
        now = datetime.now().astimezone().isoformat()
        await self.db.execute(
            "UPDATE routines SET next_run_at = ?, updated_at = ? WHERE id = ?",
            (next_at.astimezone(UTC).isoformat(), now, routine["id"]),
        )


async def append_fired_event(ctx: Any, routine: dict[str, Any], slot: str) -> None:
    """Append routine.fired (audit-only). Idempotent per routine id + run slot,
    so a crashed-and-replayed claim can't double-append. Best-effort — an
    append failure must never block the routine."""
    try:
        from server.repositories import Event, EventLogRepository

        session_key = routine["session_key"]
        await EventLogRepository(ctx.db).append(Event(
            event_type="routine.fired",
            binding_key=session_key,
            conversation_id=session_key,
            source="routine",
            external_id=f"{routine['id']}:{slot}",
            payload={"routine_id": routine["id"], "name": routine.get("name"),
                     "slot": slot},
        ))
    except Exception:
        logger.warning("routine.fired event append failed for %s",
                       routine.get("id"), exc_info=True)


def fire_routine_detached(ctx: Any, routine: dict[str, Any]) -> None:
    """Run a routine dispatch without blocking the caller (the wakeup pump)."""
    asyncio.create_task(fire_routine(ctx, routine))


async def fire_routine(ctx: Any, routine: dict[str, Any]) -> None:
    """Execute one routine run: self-contained prompt → LLM turn with delivery
    tools. Moved from the deleted RoutineSchedulerTask."""
    from uuid import uuid4

    from server.services.dispatch_runner import is_no_reply, resolve_session_model
    from server.services.llm_dispatch import LLMDispatchService
    from server.services.prompt_assembler import (
        build_chat_messages,
        load_workspace_prompt,
    )
    from server.services.session_service import SessionService
    from server.services.tool_registry import build_common_tools
    from server.services.tools import Tool
    from server.services.wake_service import session_key_to_chat_id

    session_key = routine["session_key"]
    prompt = routine["prompt"]
    name = routine["name"]

    try:
        prompt = f"{_format_routine_now(routine)}\n\n{prompt}"
        delivery_intent = bool(_ROUTINE_DELIVERY_INTENT_RE.search(routine["prompt"]))
        if delivery_intent:
            prompt += _ROUTINE_DELIVERY_SUFFIX

        session_svc = SessionService(ctx)
        await session_svc.add_message(session_key, "user", prompt, channel="routine", provenance="routine")

        settings = ctx.settings
        workspace_prompt = await load_workspace_prompt(settings.harness.workspace_dir, db=ctx.db)

        # Resolve session trust level for correct tool set
        from server.repositories.conversations import ConversationRepository
        route = await ConversationRepository(ctx.db).route_for(session_key)
        is_trusted = False
        contact_id = route["contact_id"] if route else None
        if route and contact_id:
            from server.repositories.contacts import ContactRepository
            trusted = await ContactRepository(ctx.db).is_trusted(contact_id)
            if trusted is not None:
                is_trusted = trusted

        # Routine replies are user-visible conversation turns — they follow the
        # session's /model override, same as main dispatch turns. Resolved
        # before the messages are built so the turn-scoped model line can ride
        # the system message.
        model_arg = await resolve_session_model(ctx.db, ctx.settings, session_key)

        # Routines carry their own self-contained prompt — skip session history
        # (which includes the original "set up this routine" conversation)
        messages = await build_chat_messages(
            prompt, "",
            system_content=workspace_prompt,
            current_model=model_arg or settings.openai.default_model,
            current_model_override=model_arg is not None,
        )
        tools = build_common_tools(
            ctx, session_key=session_key, is_trusted=is_trusted,
            contact_id=contact_id, include_routines=False,
            restricted=False,   # owner-configured automation, no human sender
        )

        # Add channel-specific delivery tools
        wa_bridge = ctx.whatsapp_bridge
        chat_id = session_key_to_chat_id(session_key)
        sent: dict[str, Any] = {"ok": False, "texts": [], "seq": 0}
        routine_dispatch_id = str(uuid4())
        if chat_id and wa_bridge and wa_bridge.connected:
            async def _send_whatsapp_message(text: str, media_path: str = "") -> str:
                # Through the effects outbox like every turn send (2026-10-08):
                # durable record, idempotency, pump retries — and the
                # delivered text lands in history (routine rows were empty,
                # so Bob couldn't see what he'd posted).
                from server.services.effects import emit_and_deliver
                if is_no_reply(text):
                    return "No reply sent."
                seq = sent["seq"]
                sent["seq"] += 1
                if media_path:
                    from server.services.whatsapp_bridge_service._media import (
                        prepare_media,
                        resolve_sendable_media,
                    )

                    resolved = resolve_sendable_media(
                        settings.harness.workspace_dir, media_path)
                    if isinstance(resolved, str):
                        return resolved
                    prepared = await prepare_media(str(resolved))
                    if prepared is None:
                        return "Error: failed to prepare media for sending"
                    result = await emit_and_deliver(
                        ctx, kind="whatsapp_send_media",
                        idempotency_key=f"routine_media:{routine_dispatch_id}:{seq}",
                        payload={"chat_id": chat_id, "file_path": prepared,
                                 "caption": text})
                    if not result.get("ok"):
                        return f"Error sending media: {result.get('error', 'delivery failed')}"
                    sent["ok"] = True
                    sent["texts"].append(f"[Image: {text}]" if text else f"[Image: {resolved.name}]")
                    return f"Media sent (request_id={result.get('external_result_id')})"
                result = await emit_and_deliver(
                    ctx, kind="whatsapp_send",
                    idempotency_key=f"routine_send:{routine_dispatch_id}:{seq}",
                    payload={"chat_id": chat_id, "text": text})
                if not result.get("ok"):
                    return f"Error sending message: {result.get('error', 'delivery failed')}"
                sent["ok"] = True
                sent["texts"].append(text)
                return f"Message sent (request_id={result.get('external_result_id')})"

            tools.append(Tool(
                name="send_whatsapp_message",
                description=(
                    "Post a message to the group chat, optionally attaching an image or "
                    "media file (media_path, relative to the workspace). Only call this "
                    "when the routine's instructions explicitly say to post to the chat. "
                    "For one-line confirmations or anything marked 'in this session "
                    "only', do NOT call it — your final text output is the reply and is "
                    "logged to the conversation transcript without it."
                ),
                parameters={
                    "text": {"type": "string", "description": "The message text to send (used as caption when media_path is provided)."},
                    "media_path": {"type": "string", "description": "Optional path to an image or media file, relative to the workspace directory."},
                },
                required=["text"],
                handler=_send_whatsapp_message,
            ))

        # MCP tools last: global + this conversation's attached servers,
        # namespaced mcp_<server>_<tool> (services/mcp_service.py).
        from server.services.mcp_service import make_mcp_tools, mcp_transparency_note
        tools.extend(await make_mcp_tools(
            ctx, session_key=session_key, is_trusted=is_trusted,
            reserved={t.name for t in tools}))
        mcp_note = await mcp_transparency_note(
            ctx, session_key=session_key, is_trusted=is_trusted)
        if mcp_note:
            workspace_prompt += "\n\n" + mcp_note

        dispatch_id = routine_dispatch_id
        budget: dict[str, bool] = {}
        response = await LLMDispatchService(ctx).run_turn(
            messages, tools,
            model=model_arg,
            time_limit_seconds=ROUTINE_WALL_CLOCK_SECONDS,
            call_category="routine",
            session_key=session_key,
            dispatch_id=dispatch_id,
            budget_stats=budget,
        )

        # Cutoff rescue (2026-09-14 crypto-report incident): the turn hit
        # its wall-clock budget mid-loop, wrote its wrap-up as text, and
        # never called the send tool — the report was archived silently
        # (dispatched=1 in the DB, nothing in WhatsApp). A delivery-intent
        # routine that gets cut with un-sent, non-NO_REPLY text gets that
        # text delivered by us; session-only routines keep their
        # silent-by-design outcome.
        if ((budget.get("hit_wall_clock") or budget.get("hit_iteration_cap"))
                and not sent.get("ok")
                and chat_id and wa_bridge and wa_bridge.connected
                and delivery_intent
                and response.strip() and not is_no_reply(response)):
            try:
                from server.services.effects import emit_and_deliver
                rescue_text = ("(auto-delivered — routine hit its time budget "
                               "mid-turn)\n" + response)
                result = await emit_and_deliver(
                    ctx, kind="whatsapp_send",
                    idempotency_key=f"routine_rescue:{dispatch_id}",
                    payload={"chat_id": chat_id, "text": rescue_text})
                if result.get("ok"):
                    sent["texts"].append(rescue_text)
                logger.warning(
                    "routine cutoff rescue: delivered un-sent routine output "
                    "after budget cutoff (routine=%s, session=%s, "
                    "dispatch=%s, chars=%d)",
                    name, session_key, dispatch_id, len(response))
            except Exception:
                logger.exception(
                    "routine cutoff rescue failed (routine=%s, session=%s)",
                    name, session_key)

        # What the chat SAW is the record when the routine posted; the
        # internal final text stays the record otherwise (session-only runs).
        record = "\n\n".join(sent["texts"]) if sent["texts"] else response
        await session_svc.add_message(session_key, "assistant", record, channel="routine", dispatch_id=dispatch_id, provenance="routine")

        await RoutineService(ctx).mark_run(routine["id"])

        logger.info("Routine '%s' fired for session %s", name, session_key)
    except Exception:
        logger.exception("Routine '%s' failed for session %s", name, session_key)
