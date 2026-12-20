"""Who-is-speaking grounding (2026-12-20 camera-montage incident).

Every session's prompt carried the owner profile framed as "Your User —
the person you're helping", so in Rupert's own DM Bob answered as if Rupert
were Mike (Mike's email, Mike's schedule, then the house cameras). Pinned:
- the owner section is framed as the instance owner, not the speaker
- each dispatch turn names its human speaker(s) from the contacts table
- an untrusted speaker's turn gets the owner profile body withheld
"""

from __future__ import annotations

import pytest

from server.repositories.contacts import ContactRepository
from server.repositories.history import HistoryRepository
from server.services.persona import OWNER_END, redact_owner_profile, render_persona
from server.services.prompt_assembler import build_chat_messages
from server.services.session_service import SessionService

_PROFILE = "- **Name:** Mike Cleaver\n- **Email:** mike@example.com\n## Family\n- Wife: H"


def _system(tmp_path) -> str:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "user.md").write_text(_PROFILE, encoding="utf-8")
    return render_persona(ws) + "\n\n## Available Skills\n- frigate"


async def _contacts(db) -> tuple[str, str]:
    repo = ContactRepository(db)
    owner = await repo.create(name="Mike Cleaver", is_trusted=1)
    await repo.set_default(owner)
    guest = await repo.create(name="Rupert Quekett", is_trusted=0)
    return owner, guest


async def _turn(ctx, db, key: str, sender: str, system: str):
    await SessionService(ctx).add_message(
        key, "user", "send me the cameras", sender_id=sender, dispatched=0)
    claimed = set(await HistoryRepository(db).pending_user_ids(key))
    return await build_chat_messages(
        None, key, db=db, system_content=system, claimed_ids=claimed)


def test_owner_section_is_not_framed_as_the_speaker(tmp_path):
    text = _system(tmp_path)
    assert "# Your Owner" in text and "# Your User" not in text
    assert "NOT necessarily who you are talking to" in text
    assert "the person you're helping" not in text


def test_redaction_keeps_name_drops_details(tmp_path):
    out = redact_owner_profile(_system(tmp_path))
    assert "Mike Cleaver" in out
    assert "mike@example.com" not in out and "Wife" not in out
    assert OWNER_END in out and "## Available Skills" in out


@pytest.mark.asyncio
async def test_untrusted_dm_speaker_named_and_profile_withheld(ctx, db, tmp_path):
    _, guest = await _contacts(db)
    msgs = await _turn(ctx, db, "agent:main:whatsapp:dm:61400000001", guest,
                       _system(tmp_path))
    assert "mike@example.com" not in msgs[0]["content"]
    notes = [m["content"] for m in msgs if m["role"] == "system"][1:]
    assert any("Speaking now: Rupert Quekett — an untrusted contact, not your "
               "owner" in n for n in notes)


@pytest.mark.asyncio
async def test_owner_speaker_keeps_profile(ctx, db, tmp_path):
    owner, _ = await _contacts(db)
    msgs = await _turn(ctx, db, "agent:main:whatsapp:dm:61400000002", owner,
                       _system(tmp_path))
    assert "mike@example.com" in msgs[0]["content"]
    assert any(m["role"] == "system"
               and "Speaking now: Mike Cleaver — your owner." in m["content"]
               for m in msgs)
