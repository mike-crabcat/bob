"""Tests for session tools — access scoping and recent-message reads.

Regression context (2026-08-17): a routine run in a WhatsApp group session
resolved to is_trusted=False with contact_id=None (group routes carry no
contact), and find_session's untrusted filter then hid every session — the
routine could not see even the conversation it was posting into, so it worked
from stale remembered confirmations.
"""

from __future__ import annotations

import json

import pytest

from server.services.session_tools import make_session_tools
from server.services.session_service import SessionService

GROUP_KEY = "agent:main:whatsapp:group:111"
OTHER_GROUP_KEY = "agent:main:whatsapp:group:222"
DM_KEY = "agent:main:whatsapp:dm:61400000001"

NOW = "2026-08-17T09:00:00+00:00"


@pytest.fixture
async def seeded(ctx):
    """Two group sessions, one DM session, and messages in the first group."""
    await ctx.db.execute(
        "INSERT INTO whatsappgroups (id, whatsapp_jid, name, created_at, updated_at) "
        "VALUES ('g1', '111@g.us', 'Leeming Boys', ?, ?)", (NOW, NOW))
    await ctx.db.execute(
        "INSERT INTO whatsappgroups (id, whatsapp_jid, name, created_at, updated_at) "
        "VALUES ('g2', '222@g.us', 'AI Doom', ?, ?)", (NOW, NOW))
    await ctx.db.execute(
        "INSERT INTO contacts (id, name, phone_number, created_at, updated_at) "
        "VALUES ('c1', 'Trevor', '+61431939512', ?, ?)", (NOW, NOW))
    await ctx.db.execute(
        "INSERT INTO contacts (id, name, phone_number, created_at, updated_at) "
        "VALUES ('c2', 'Mike', '+61400000001', ?, ?)", (NOW, NOW))

    # find_session reads bindings (Increment 4).
    from server.repositories.conversations import ConversationRepository
    repo = ConversationRepository(ctx.db)
    await repo.ensure(GROUP_KEY, address="111@g.us", endpoint_kind="group")
    await repo.ensure(OTHER_GROUP_KEY, address="222@g.us", endpoint_kind="group")
    await repo.ensure(DM_KEY, address="+61400000001", endpoint_kind="dm")
    await ctx.db.execute(
        "UPDATE bindings SET contact_id = 'c2' WHERE session_key = ?", (DM_KEY,))

    session_svc = SessionService(ctx)
    # Distinct timestamps: the paging cursor is strictly-before, so messages
    # sharing one second would be skipped at a page boundary (documented edge).
    await ctx.db.execute(
        "INSERT INTO messages (conversation_id, role, content, channel, created_at) "
        "VALUES (?, 'user', ?, 'whatsapp', '2026-08-17 09:00:01')",
        (GROUP_KEY, "Lunch Sunday?"))
    await ctx.db.execute(
        "INSERT INTO messages (conversation_id, role, content, channel, sender_id, created_at) "
        "VALUES (?, 'user', ?, 'whatsapp', 'c1', '2026-08-17 09:00:02')",
        (GROUP_KEY, "I'm in and I'm bringing my kids"))
    await ctx.db.execute(
        "INSERT INTO messages (conversation_id, role, content, channel, created_at) "
        "VALUES (?, 'assistant', ?, 'whatsapp', '2026-08-17 09:00:03')",
        (GROUP_KEY, "Noted."))
    return ctx


def _tool(tools, name):
    return next(t for t in tools if t.name == name)


# ---------------------------------------------------------------------------
# find_session — accessible-set scoping
# ---------------------------------------------------------------------------


async def test_untrusted_group_context_finds_own_session(seeded):
    # The production bug: untrusted + no contact previously saw nothing.
    tools = make_session_tools(seeded, is_trusted=False, contact_id=None, session_key=GROUP_KEY)
    result = json.loads(await _tool(tools, "find_session").handler(query="Leeming Boys"))
    keys = [m["session_key"] for m in result["matches"]]
    assert GROUP_KEY in keys


async def test_untrusted_group_context_cannot_find_other_sessions(seeded):
    tools = make_session_tools(seeded, is_trusted=False, contact_id=None, session_key=GROUP_KEY)
    result = json.loads(await _tool(tools, "find_session").handler(query="AI Doom"))
    assert result["matches"] == []


async def test_untrusted_contact_finds_participating_sessions(seeded):
    # Trevor participates in the Leeming Boys group but is dispatching from his DM.
    await seeded.db.execute(
        "INSERT INTO participants (conversation_id, identifier, display_name, contact_id, is_trusted, last_active_at) "
        "VALUES (?, '+61431939512', 'Trevor', 'c1', 0, ?)", (GROUP_KEY, NOW))
    tools = make_session_tools(seeded, is_trusted=False, contact_id="c1", session_key=DM_KEY)
    result = json.loads(await _tool(tools, "find_session").handler(query="Leeming Boys"))
    assert GROUP_KEY in [m["session_key"] for m in result["matches"]]
    result = json.loads(await _tool(tools, "find_session").handler(query="AI Doom"))
    assert result["matches"] == []


async def test_trusted_context_finds_all_sessions(seeded):
    tools = make_session_tools(seeded, is_trusted=True, session_key=GROUP_KEY)
    result = json.loads(await _tool(tools, "find_session").handler(query="AI Doom"))
    assert OTHER_GROUP_KEY in [m["session_key"] for m in result["matches"]]


# ---------------------------------------------------------------------------
# get_session_messages — reads with sender attribution
# ---------------------------------------------------------------------------


async def test_get_session_messages_defaults_to_current_session(seeded):
    tools = make_session_tools(seeded, is_trusted=False, contact_id=None, session_key=GROUP_KEY)
    result = json.loads(await _tool(tools, "get_session_messages").handler())
    assert result["session_key"] == GROUP_KEY
    contents = [m["content"] for m in result["messages"]]
    # Oldest first, most recent last
    assert contents == ["Lunch Sunday?", "I'm in and I'm bringing my kids", "Noted."]


async def test_get_session_messages_aliases_literal_current(seeded):
    """session_key="current" must resolve to the calling session, not read
    as a foreign key and get denied (2026-10-08: the rain-jacket routine's
    mandatory history check died on exactly this and the forecast went out
    with no date context)."""
    tools = make_session_tools(seeded, is_trusted=False, contact_id=None, session_key=GROUP_KEY)
    result = json.loads(await _tool(tools, "get_session_messages").handler(
        session_key="current", limit=50))
    assert result["session_key"] == GROUP_KEY
    assert isinstance(result["messages"], list)

    # Same alias on the search tool.
    search = json.loads(await _tool(tools, "search_session_messages").handler(
        query="Lunch", session_key="current"))
    assert search["matches"], "aliased search should hit the current session"


async def test_get_session_messages_resolves_sender_names(seeded):
    tools = make_session_tools(seeded, is_trusted=False, contact_id=None, session_key=GROUP_KEY)
    result = json.loads(await _tool(tools, "get_session_messages").handler())
    by_content = {m["content"]: m for m in result["messages"]}
    assert by_content["I'm in and I'm bringing my kids"]["sender"] == "Trevor"
    assert by_content["Lunch Sunday?"]["sender"] is None


async def test_get_session_messages_renders_local_offset_timestamps(seeded, ctx):
    # 2026-09-13: raw UTC created_at values made Bob read his own 07:28
    # Sunday advert post as "23:28 Saturday night" — 8 h off and across
    # the date boundary. LLM-facing timestamps must carry the local frame.
    from datetime import UTC, datetime

    await ctx.db.execute(
        "INSERT INTO messages (id, conversation_id, role, content, channel, "
        "created_at) VALUES ('m-tz', ?, 'user', 'tz probe', 'whatsapp', "
        "'2026-09-12 23:28:51')", (GROUP_KEY,))
    tools = make_session_tools(
        ctx, is_trusted=False, contact_id=None, session_key=GROUP_KEY)
    result = json.loads(await _tool(tools, "get_session_messages").handler())
    probe = next(m for m in result["messages"] if m["content"] == "tz probe")
    expected = datetime(2026, 9, 12, 23, 28, 51, tzinfo=UTC).astimezone()
    assert probe["created_at"] == expected.isoformat(
        sep=" ", timespec="seconds")


async def test_get_session_messages_returns_most_recent_not_oldest(seeded):
    session_svc = SessionService(seeded)
    for i in range(8):
        await session_svc.add_message(GROUP_KEY, "user", f"filler {i}", channel="whatsapp")
    tools = make_session_tools(seeded, is_trusted=False, contact_id=None, session_key=GROUP_KEY)
    result = json.loads(await _tool(tools, "get_session_messages").handler(limit=5))
    contents = [m["content"] for m in result["messages"]]
    assert len(contents) == 5
    assert contents[-1] == "filler 7"
    assert "Lunch Sunday?" not in contents  # pre-fill history dropped, not kept


async def test_get_session_messages_rejects_inaccessible_session(seeded):
    tools = make_session_tools(seeded, is_trusted=False, contact_id=None, session_key=GROUP_KEY)
    result = json.loads(
        await _tool(tools, "get_session_messages").handler(session_key=OTHER_GROUP_KEY))
    assert "error" in result


async def test_trusted_get_session_messages_reads_any_session(seeded):
    tools = make_session_tools(seeded, is_trusted=True, session_key=DM_KEY)
    result = json.loads(
        await _tool(tools, "get_session_messages").handler(session_key=GROUP_KEY))
    assert len(result["messages"]) == 3


async def test_build_common_tools_wires_current_session(seeded):
    from server.services.tool_registry import build_common_tools

    tools = build_common_tools(seeded, restricted=False, session_key=GROUP_KEY, is_trusted=False, include_routines=False)
    read = _tool(tools, "get_session_messages")
    result = json.loads(await read.handler())
    assert result["session_key"] == GROUP_KEY


# ---------------------------------------------------------------------------
# get_session_messages(before=…) — paging back through full history
# ---------------------------------------------------------------------------


async def test_get_session_messages_pages_back_with_before(seeded):
    # 2026-09-13: the 200-message newest-only window landed ~4 days back in
    # busy groups — Bob had no way to read older history at all.
    tools = make_session_tools(seeded, is_trusted=False, contact_id=None, session_key=GROUP_KEY)
    page1 = json.loads(await _tool(tools, "get_session_messages").handler(limit=2))
    assert [m["content"] for m in page1["messages"]] == ["I'm in and I'm bringing my kids", "Noted."]

    # Pass back the oldest timestamp exactly as returned (local+offset form)
    oldest = page1["messages"][0]["created_at"]
    page2 = json.loads(await _tool(tools, "get_session_messages").handler(limit=2, before=oldest))
    assert [m["content"] for m in page2["messages"]] == ["Lunch Sunday?"]

    # Exhausted history → empty page, no error
    oldest2 = page2["messages"][0]["created_at"]
    page3 = json.loads(await _tool(tools, "get_session_messages").handler(before=oldest2))
    assert page3["messages"] == []


async def test_get_session_messages_before_rejects_garbage(seeded):
    tools = make_session_tools(seeded, is_trusted=False, contact_id=None, session_key=GROUP_KEY)
    result = json.loads(
        await _tool(tools, "get_session_messages").handler(before="not a timestamp"))
    assert "error" in result


# ---------------------------------------------------------------------------
# search_session_messages — content search over history
# ---------------------------------------------------------------------------


async def test_search_finds_matches_with_sender_and_snippet(seeded):
    tools = make_session_tools(seeded, is_trusted=False, contact_id=None, session_key=GROUP_KEY)
    result = json.loads(await _tool(tools, "search_session_messages").handler(query="lunch"))
    assert result["query"] == "lunch"
    assert len(result["matches"]) == 1
    m = result["matches"][0]
    assert m["snippet"] == "Lunch Sunday?"
    assert m["session_key"] == GROUP_KEY
    assert m["conversation"] == "Leeming Boys"  # label via whatsappgroups.name
    assert m["created_at"]


async def test_search_all_scans_accessible_sessions(seeded):
    session_svc = SessionService(seeded)
    await session_svc.add_message(DM_KEY, "user", "lunch plans for Friday", channel="whatsapp")
    # Trusted dispatch: session_key="all" spans every conversation
    tools = make_session_tools(seeded, is_trusted=True, session_key=GROUP_KEY)
    result = json.loads(
        await _tool(tools, "search_session_messages").handler(query="lunch", session_key="all"))
    keys = {m["session_key"] for m in result["matches"]}
    assert keys == {GROUP_KEY, DM_KEY}
    # Newest first
    assert result["matches"][0]["session_key"] == DM_KEY


async def test_search_scoped_to_untrusted_accessible_set(seeded):
    await seeded.db.execute(
        "INSERT INTO participants (conversation_id, identifier, display_name, contact_id, is_trusted, last_active_at) "
        "VALUES (?, '+61431939512', 'Trevor', 'c1', 0, ?)", (GROUP_KEY, NOW))
    session_svc = SessionService(seeded)
    await session_svc.add_message(DM_KEY, "user", "private lunch talk", channel="whatsapp")

    tools = make_session_tools(seeded, is_trusted=False, contact_id="c1", session_key=GROUP_KEY)
    # Direct foreign search denied
    denied = json.loads(await _tool(tools, "search_session_messages").handler(
        query="lunch", session_key=DM_KEY))
    assert "error" in denied
    # "all" clamps to the accessible set: DM content stays invisible
    result = json.loads(await _tool(tools, "search_session_messages").handler(
        query="private lunch talk", session_key="all"))
    assert result["matches"] == []


async def test_search_rejects_empty_query(seeded):
    tools = make_session_tools(seeded, is_trusted=False, contact_id=None, session_key=GROUP_KEY)
    result = json.loads(await _tool(tools, "search_session_messages").handler(query="  "))
    assert "error" in result
