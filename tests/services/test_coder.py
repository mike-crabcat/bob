"""The native coder (services/coder, docs/coder-plan.md): tools, the
continuous loop, ask_bob park/resume, steering, budgets, compaction,
restart resume and spawn routing."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Awaitable, Callable

import pytest

from server.services.coder import runner as coder_runner
from server.services.coder.runner import CoderRunner, plan_answer_approves
from server.services.coder.state import CoderState
from server.services.coder.tools import make_coder_tools


@pytest.fixture
def ws(ctx, tmp_path) -> Path:
    w = tmp_path / "ws"
    w.mkdir()
    ctx.settings.harness.workspace_dir = w
    return w


def _state(ws: Path, **kw: Any) -> CoderState:
    s = CoderState(subagent_id="abcdef12-0000-0000-0000-000000000000", task="t",
                   parent_session_key="parent", session_key="subagent:parent:abcdef12",
                   workspace=str(ws), **kw)
    s.task_dir.mkdir(parents=True, exist_ok=True)
    return s


def _tools(ctx, state) -> dict[str, Any]:
    return {t.name: t.handler for t in make_coder_tools(ctx, state)}


# ------------------------------------------------------------------ tools

async def test_edit_requires_read_and_stale_guard(ctx, ws):
    (ws / "a.py").write_text("x = 1\n")
    st = _state(ws)
    t = _tools(ctx, st)
    out = await t["edit_file"](path="a.py", old_string="x = 1", new_string="x = 2")
    assert "read a.py with read_file" in out
    await t["read_file"](path="a.py")
    assert "x = 2" in await t["edit_file"](path="a.py", old_string="x = 1", new_string="x = 2")
    (ws / "a.py").write_text("x = 99\n")   # someone else edits
    out = await t["edit_file"](path="a.py", old_string="x = 99", new_string="x = 3")
    assert "changed since you last read it" in out
    assert (ws / "a.py").read_text() == "x = 99\n"


async def test_write_patch_snapshot_diff_and_undo(ctx, ws):
    (ws / "keep.py").write_text("a = 1\n")
    st = _state(ws)
    t = _tools(ctx, st)
    assert "Created new.py" in await t["write_file"](path="new.py", content="print(1)\n")
    out = await t["apply_patch"](patch="*** Begin Patch\n*** Update File: keep.py\n-a = 1\n+a = 2\n*** End Patch")
    assert out.startswith("Patch applied")
    diff = st.combined_diff()
    assert "+a = 2" in diff and "+print(1)" in diff
    st.undo_all()
    assert (ws / "keep.py").read_text() == "a = 1\n" and not (ws / "new.py").exists()


async def test_patch_refused_atomically_on_bad_hunk(ctx, ws):
    (ws / "one.py").write_text("x = 1\n")
    (ws / "two.py").write_text("y = 1\n")
    t = _tools(ctx, _state(ws))
    out = await t["apply_patch"](patch="*** Begin Patch\n*** Update File: one.py\n-x = 1\n+x = 2\n"
                                       "*** Update File: two.py\n-nope\n+y = 2\n*** End Patch")
    assert out.startswith("Error: patch not applied")
    assert (ws / "one.py").read_text() == "x = 1\n"


async def test_signoff_blocks_changes_until_approved(ctx, ws):
    st = _state(ws, signoff="plan")
    t = _tools(ctx, st)
    assert "plan signed off" in await t["write_file"](path="x.py", content="1\n")
    assert "Created" in await t["write_file"](path=f"{st.task_dir_rel}/notes.md", content="ok\n")
    st.plan_approved = True
    assert "Created x.py" in await t["write_file"](path="x.py", content="1\n")


def _live_skill(ws: Path) -> Path:
    d = ws / "skills" / "game"
    (d / "daemon").mkdir(parents=True)
    (d / "daemon" / "server.py").write_text("serve()\n")
    (d / "skill.md").write_text("# game\n")
    return d


async def test_existing_skill_files_cannot_be_deleted_or_overwritten(ctx, ws):
    # 2026-10-25: a stale goal's coder deleted a live game's daemon as "stale artifacts".
    d = _live_skill(ws)
    st = _state(ws)
    t = _tools(ctx, st)
    out = await t["apply_patch"](patch="*** Begin Patch\n*** Delete File: skills/game/daemon/server.py\n*** End Patch")
    assert out.startswith("Error: patch not applied") and "skills/game is an existing skill" in out
    assert "ask_bob(kind='approval')" in out
    out = await t["write_file"](path="skills/game/skill.md", content="# mine now\n")
    assert "refused to overwrite skills/game/skill.md" in out
    out = await t["bash"](command="rm -rf skills/game/daemon")
    assert "refused to run a delete/move command" in out
    assert (d / "daemon" / "server.py").exists() and (d / "skill.md").read_text() == "# game\n"
    # edits and new files are still free; so is reworking a file this run created
    await t["read_file"](path="skills/game/skill.md")
    assert "Error" not in await t["edit_file"](path="skills/game/skill.md", old_string="# game", new_string="# Game")
    assert "Created" in await t["write_file"](path="skills/game/extra.py", content="1\n")
    assert "Overwrote" in await t["write_file"](path="skills/game/extra.py", content="2\n")
    assert "Created" in await t["write_file"](path="skills/fresh/skill.md", content="# new\n")
    # an approval ask is tagged with the skill; once unlocked, deletes go through
    await t["ask_bob"](question="Delete skills/game/daemon/server.py? It is replaced by new.py", kind="approval")
    assert st.pending_question is not None and st.pending_question["skill"] == "game"
    st.skill_unlocks.append("game")
    assert (await t["apply_patch"](patch="*** Begin Patch\n*** Delete File: skills/game/daemon/server.py\n"
                                         "*** End Patch")).startswith("Patch applied")


async def test_grep_glob_plan_ask_finish(ctx, ws):
    (ws / "src").mkdir()
    (ws / "src" / "m.py").write_text("def needle():\n    pass\n")
    st = _state(ws)
    t = _tools(ctx, st)
    assert "src/m.py:1:def needle" in await t["grep"](pattern="needle")
    assert "src/m.py" in await t["glob"](pattern="**/*.py")
    assert "1/2 done" in await t["update_plan"](steps=[{"step": "a", "status": "done"},
                                                       {"step": "b", "status": "in_progress"}])
    assert (st.task_dir / "PLAN.md").read_text().count("[x]") == 1
    assert "pauses" in await t["ask_bob"](question="which db?", kind="clarify")
    assert st.status == "parked" and st.pending_question == {"question": "which db?", "kind": "clarify"}
    assert "don't exist" in await t["finish"](result="done", artifacts=["missing.png"])
    assert await t["finish"](result="done", artifacts=["src/m.py"]) == "Finished."
    assert st.finished == {"result": "done", "artifacts": ["src/m.py"]}


async def test_ask_bob_clarify_cap(ctx, ws):
    st = _state(ws, questions_asked=4)
    assert "decide this one yourself" in await _tools(ctx, st)["ask_bob"](question="q")


def test_plan_answer_classification():
    assert plan_answer_approves("Yes, go ahead")
    assert plan_answer_approves("approved")
    assert not plan_answer_approves("no, use postgres instead")
    assert not plan_answer_approves("looks ok but change step 2")
    assert not plan_answer_approves("hmm")


# ----------------------------------------------------------------- runner

Step = Callable[[list[dict[str, Any]], dict[str, Any], dict[str, Any]], Awaitable[str | None]]


@pytest.fixture
def scripted(monkeypatch):
    """Fake run_turn driven by a list of steps. Each step gets (messages,
    tool handlers, kwargs), may call tools, and returns the turn's text
    (None = this segment hit its iteration cap). The fake honours the
    real hooks: on_iteration after each step, should_stop → "", and
    inject_messages before the step."""
    from server.services.llm_dispatch import LLMDispatchService
    steps: list[Step] = []
    seen: list[list[dict[str, Any]]] = []

    async def _run_turn(self, messages, tools, **kw):
        handlers = {t.name: t.handler for t in tools}
        extra = await kw["inject_messages"]()
        messages.extend(extra)
        seen.append([dict(m) for m in messages])
        step = steps.pop(0)
        text = await step(messages, handlers, kw)
        await kw["on_iteration"](messages)
        if kw["should_stop"]():
            return ""
        if text is None:
            kw["budget_stats"]["hit_iteration_cap"] = True
            return ""
        return text

    async def _prompt(self, messages, **kw):
        return "SUMMARY: did things"

    monkeypatch.setattr(LLMDispatchService, "run_turn", _run_turn)
    monkeypatch.setattr(LLMDispatchService, "prompt", _prompt)
    return {"steps": steps, "seen": seen}


@pytest.fixture
def parent(monkeypatch):
    got: dict[str, list[Any]] = {"notify": [], "wake": []}

    async def _notify(self, subagent_id, text, failed=False):
        got["notify"].append((subagent_id, text, failed))

    async def _wake(ctx, session_key, content, **kw):
        got["wake"].append((session_key, content, kw))
        return True

    from server.services.subagent_service import SubagentService
    monkeypatch.setattr(SubagentService, "_notify_parent", _notify)
    monkeypatch.setattr("server.services.wake_service.wake_conversation", _wake)
    return got


async def _spawn(ctx, task="Fix the bug in calc.py", signoff="none") -> str:
    from server.services.subagent_service import SubagentService
    res = await SubagentService(ctx).create_subagent(task, "parent", agent_type="coder",
                                                     signoff=signoff)
    assert res["ok"], res
    return res["subagent_id"]


async def _settle(ctx, sid: str, *, timeout: float = 5.0) -> dict[str, Any]:
    from server.repositories.subagents import SubagentRepository
    for _ in range(int(timeout / 0.02)):
        t = coder_runner._running.get(sid)  # pyright: ignore[reportPrivateUsage]
        if t is None or t.done():
            break
        await asyncio.sleep(0.02)
    return await SubagentRepository(ctx.db).get(sid) or {}


async def test_finish_flow_relays_result_and_diff(ctx, ws, scripted, parent):
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n")

    async def work(msgs, t, kw):
        await t["read_file"](path="calc.py")
        await t["edit_file"](path="calc.py", old_string="a - b", new_string="a + b")
        await t["finish"](result="Fixed add()", artifacts=[])
        return None

    scripted["steps"].append(work)
    sid = await _spawn(ctx)
    row = await _settle(ctx, sid)
    assert row["status"] == "waiting_for_parent"
    assert "Fixed add()" in row["result"] and "calc.py" in row["result"]
    assert (ws / "calc.py").read_text().endswith("a + b\n")
    assert (ws / "coder" / sid[:8] / "changes.diff").read_text().count("+    return a + b") == 1
    assert parent["notify"] and parent["notify"][0][0] == sid


async def test_ask_bob_parks_wakes_parent_and_resumes_on_answer(ctx, ws, scripted, parent):
    async def ask(msgs, t, kw):
        await t["update_plan"](steps=[{"step": "rewrite parser", "status": "pending"}])
        await t["ask_bob"](question="Plan: rewrite parser. OK?", kind="plan_signoff")
        return "should not be seen"

    async def after(msgs, t, kw):
        last = msgs[-1]["content"]
        assert "answer to your plan_signoff question" in last and "plan approval" in last
        assert "Created" in await t["write_file"](path="parser.py", content="ok\n")
        await t["finish"](result="parser rewritten")
        return None

    scripted["steps"] += [ask, after]
    sid = await _spawn(ctx, signoff="plan")
    row = await _settle(ctx, sid)
    assert row["status"] == "waiting_for_parent"
    assert row["result"].startswith("[waiting for your answer — plan_signoff]")
    (key, content, kw), = parent["wake"]
    assert key == "parent" and kw["provenance"] == "report"
    assert "Plan: rewrite parser" in content and f'subagent_id="{sid[:8]}"' in content

    from server.services.subagent_service import SubagentService
    out = await SubagentService(ctx).message_subagent(sid, "Yes, go ahead")
    assert out["ok"] and out["status"] == "running"
    row = await _settle(ctx, sid)
    assert "parser rewritten" in row["result"]


@pytest.mark.parametrize("answer, unlocked", [("Yes, go ahead", True), ("No, leave it alone", False)])
async def test_skill_approval_answer_unlocks_only_on_yes(ctx, ws, scripted, parent, answer, unlocked):
    _live_skill(ws)
    patch = "*** Begin Patch\n*** Delete File: skills/game/skill.md\n*** End Patch"

    async def ask(msgs, t, kw):
        assert "existing skill" in await t["apply_patch"](patch=patch)
        await t["ask_bob"](question="Delete skills/game/skill.md?", kind="approval")
        return "should not be seen"

    async def after(msgs, t, kw):
        out = await t["apply_patch"](patch=patch)
        assert out.startswith("Patch applied") == unlocked
        await t["finish"](result="done")
        return None

    scripted["steps"] += [ask, after]
    sid = await _spawn(ctx)
    await _settle(ctx, sid)
    from server.services.subagent_service import SubagentService
    await SubagentService(ctx).message_subagent(sid, answer, parent_session_key="parent")
    await _settle(ctx, sid)
    assert ("game" in CoderState.load(ws, sid).skill_unlocks) == unlocked
    assert (ws / "skills" / "game" / "skill.md").exists() != unlocked


async def test_message_while_running_lands_at_next_tool_boundary(ctx, ws, scripted, parent):
    sid_box: dict[str, str] = {}

    async def first(msgs, t, kw):
        from server.services.subagent_service import SubagentService
        out = await SubagentService(ctx).message_subagent(sid_box["id"], "use tabs, not spaces")
        assert out["ok"] and "next tool call" in out["note"]
        return None   # segment cap → loop continues, drains the inbox

    async def second(msgs, t, kw):
        assert any("use tabs, not spaces" in str(m.get("content")) for m in msgs)
        await t["finish"](result="done with tabs")
        return None

    scripted["steps"] += [first, second]
    sid = await _spawn(ctx)
    sid_box["id"] = sid
    row = await _settle(ctx, sid)
    assert "done with tabs" in row["result"]


async def test_no_finish_nudged_then_auto_finished(ctx, ws, scripted, parent):
    async def talk(msgs, t, kw):
        return "I think it's done"
    scripted["steps"] += [talk, talk, talk]
    sid = await _spawn(ctx)
    row = await _settle(ctx, sid)
    assert "I think it's done" in row["result"]
    nudges = [m for m in scripted["seen"][-1] if "only ends when you call finish" in str(m.get("content"))]
    assert len(nudges) == 2


async def test_budget_wraps_up_with_state_kept(ctx, ws, scripted, parent):
    ctx.settings.coder.total_iterations = 2

    async def busy(msgs, t, kw):
        await t["update_plan"](steps=[{"step": "a", "status": "done"},
                                      {"step": "b", "status": "pending"}])
        return None

    scripted["steps"] += [busy, busy, busy]
    sid = await _spawn(ctx)
    row = await _settle(ctx, sid)
    assert row["result"].startswith("Stopped: budget reached")
    assert "Done: a" in row["result"] and "Left: b" in row["result"]


async def test_compaction_rebuilds_context_from_notes(ctx, ws, scripted, parent):
    ctx.settings.coder.compact_chars = 10

    async def chat(msgs, t, kw):
        return "progress, no finish"

    async def check(msgs, t, kw):
        assert len(msgs) <= 3 and "SUMMARY: did things" in msgs[1]["content"]
        await t["finish"](result="ok")
        return None

    scripted["steps"] += [chat, check]
    sid = await _spawn(ctx)
    await _settle(ctx, sid)
    assert "SUMMARY: did things" in (ws / "coder" / sid[:8] / "NOTES.md").read_text()


async def test_restart_resumes_running_coder_from_checkpoint(ctx, ws, scripted, parent):
    from server.repositories.subagents import SubagentRepository
    from server.services.subagent_service import SubagentService

    sid = "feedface-0000-0000-0000-000000000000"
    await SubagentRepository(ctx.db).insert(
        subagent_id=sid, parent_session_key="parent", session_key="subagent:parent:feedface",
        task="t", agent_type="coder", persona=0, model="", contact_id=None,
        modality="phone", now_iso="2026-10-18T00:00:00+00:00")
    await SubagentRepository(ctx.db).set_status(sid, "running", "2026-10-18T00:00:00+00:00")
    st = CoderState(subagent_id=sid, task="t", parent_session_key="parent",
                    session_key="subagent:parent:feedface", workspace=str(ws))
    st.save()
    st.save_transcript([{"role": "system", "content": "s"}, {"role": "user", "content": "t"}])
    assert await SubagentService(ctx).cleanup_stale() == 0   # coders are not failed

    async def resumed(msgs, t, kw):
        assert "Bob restarted while you were working" in msgs[-1]["content"]
        await t["finish"](result="resumed fine")
        return None

    scripted["steps"].append(resumed)
    assert await CoderRunner(ctx).resume_all() == 1
    row = await _settle(ctx, sid)
    assert "resumed fine" in row["result"]


# ---------------------------------------------------------------- routing

def test_routing_and_kill_switch(ctx):
    from server.services.subagent_service import resolve_coding_agent, spawn_refusal
    s = ctx.settings
    s.coder.default_route = False
    assert resolve_coding_agent("coder", s) == "coder"
    assert resolve_coding_agent("code", s) == "claude"
    assert resolve_coding_agent("", s) == "claude" and resolve_coding_agent(None, s) == "claude"
    s.coder.default_route = True
    assert resolve_coding_agent("code", s) == "coder"
    assert resolve_coding_agent("general", s) == "coder"
    assert resolve_coding_agent("claude", s) == "claude"      # explicit stays Claude
    assert resolve_coding_agent("", s) == "coder"             # omitted → the default worker
    assert resolve_coding_agent("openai_voice", s) is None
    assert spawn_refusal("write scratch/x.py", "coder") is None
    assert "NOT SPAWNED" in (spawn_refusal("use get_session_messages to read the chat", "coder") or "")


async def test_coder_off_refuses(ctx, ws):
    from server.services.subagent_service import SubagentService
    ctx.settings.coder.enabled = False
    res = await SubagentService(ctx).create_subagent("x", "parent", agent_type="coder")
    assert not res["ok"] and "BOB_CODER=off" in res["error"]


def test_state_roundtrip(ws):
    st = _state(ws, signoff="plan")
    st.plan = [{"step": "x", "status": "done"}]
    st.save()
    st.push_inbox("hi")
    st.push_inbox("there")
    st.save()                                   # a state save must not touch the inbox
    back = CoderState.load(ws, st.subagent_id)
    assert back is not None and back.plan == st.plan and back.signoff == "plan"
    assert back.drain_inbox() == ["hi", "there"] and back.drain_inbox() == []
    assert json.loads((st.task_dir / "state.json").read_text())["subagent_id"] == st.subagent_id
