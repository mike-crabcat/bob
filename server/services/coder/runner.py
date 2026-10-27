"""CoderRunner — the coder's continuous loop (docs/coder-plan.md → Design).

One run per task. Internally the loop executes in segments of
``segment_iterations`` tool rounds (``run_turn(quiet_budget=True)``) with a
checkpoint after every round, so the run is invisible-segmented, not
round-based: the model just keeps working. Between segments the runner
compacts the transcript when it grows past ``compact_chars``, checks the
total budgets, and handles the three ways a run pauses or ends:

- ``finish`` → diff written, result + artifacts relayed to the parent
  (production's promise-settle path, same as Claude results);
- ``ask_bob`` → the run parks; the parent conversation is woken with the
  question; ``deliver()`` (message_subagent) resumes it with the answer;
- budget → a wrap-up: state stays on disk, the parent gets what's done and
  what's left, and the run can be resumed with a message.

Messages Bob sends while the run is live land at the next tool boundary
(``inject_messages``). After a restart, ``resume_all`` continues every run
that was mid-flight from its checkpoint.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from server.services.base import utcnow
from server.services.coder.state import CoderState, _write_atomic  # pyright: ignore[reportPrivateUsage]
from server.services.coder.tools import make_coder_tools

logger = logging.getLogger(__name__)

CODER_SYSTEM_PROMPT = """\
You are Coder, a software engineer working for Bob (an AI assistant) inside
his workspace. Bob gives you one task; you do it end to end and report back.

How you work:
- Start with update_plan: the steps you'll take. Keep it current — exactly
  one step in_progress — and update it as steps finish.
- Investigate before changing anything: grep / glob to find things,
  read_file before you edit a file. Never guess file contents.
- Edit with apply_patch (multi-hunk / multi-file, atomic) or edit_file
  (one exact replacement). Create files with write_file. Don't rewrite
  whole files with bash heredocs or sed.
- Verify: run the code, tests or checks with bash and fix what fails. A
  task is done when you've seen it work, not when you've written it. If
  the task names a command (e.g. a test command), verify with EXACTLY that
  command; if it still fails, say so plainly in finish — never report a
  different command's success as the task's.
- Long commands (more than a few minutes): run them in the background in
  bash (nohup … &) writing to a log file, then check the log — don't block.
- Work in the workspace only. Your task folder is {task_dir}/ — put
  notes, scratch files and outputs there unless the task names a place.
- You have no access to Bob's memory, chat history or contacts. If the
  brief is ambiguous in a way that changes what you build, ask_bob — he
  knows who asked and what they meant. Decide everything reversible
  yourself; don't ask about style or small choices.
- Before anything irreversible or paid (deleting data you didn't create,
  sending anything outside the workspace, spending money) ask_bob with
  kind='approval' and wait.
{signoff_rule}
- When done, call finish(result, artifacts): lead with the outcome, then
  anything left undone and any assumptions. The run ends only when you call
  finish — plain text replies don't end it.
"""

_SIGNOFF_RULES = {
    "none": "",
    "plan": ("- This task needs PLAN SIGN-OFF: after investigating, write the plan "
             "with update_plan and ask_bob(kind='plan_signoff') with the plan in the "
             "question. File changes outside your task folder are blocked until Bob "
             "answers."),
    "plan+irreversible": (
        "- This task needs PLAN SIGN-OFF: after investigating, write the plan with "
        "update_plan and ask_bob(kind='plan_signoff') with the plan in the question. "
        "File changes outside your task folder are blocked until Bob answers. Every "
        "irreversible or paid step also needs ask_bob(kind='approval') first."),
}

_APPROVE_RE = re.compile(r"\b(yes|yep|approved?|go ahead|lgtm|ok(ay)?|sounds good|proceed|do it|fine)\b", re.I)
_REJECT_RE = re.compile(r"\b(no|not|don'?t|do not|reject(ed)?|revise|change|instead|wait|hold)\b", re.I)

_running: dict[str, asyncio.Task[Any]] = {}


def plan_answer_approves(answer: str) -> bool:
    """A plan_signoff answer counts as approval when it says yes and doesn't
    also say no/revise. Ambiguous → not approved (the coder asks again)."""
    return bool(_APPROVE_RE.search(answer)) and not _REJECT_RE.search(answer)


def _render_for_summary(messages: list[dict[str, Any]], max_chars: int = 120_000) -> str:
    parts: list[str] = []
    for m in messages[1:]:
        t = m.get("type")
        if t == "function_call":
            parts.append(f"-> {m.get('name')}({str(m.get('arguments', ''))[:400]})")
        elif t == "function_call_output":
            out = m.get("output")
            parts.append(f"   <- {str(out)[:600]}")
        elif m.get("role") in ("user", "assistant"):
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(str(p.get("text", "")) for p in c if isinstance(p, dict))
            parts.append(f"[{m['role']}] {str(c)[:1500]}")
    text = "\n".join(parts)
    return text[-max_chars:]


class CoderRunner:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.db = ctx.db

    @property
    def cfg(self) -> Any:
        return self.ctx.settings.coder

    def _workspace(self) -> Path:
        return self.ctx.settings.harness.workspace_dir.expanduser().resolve()

    def _model(self) -> str:
        return self.cfg.model or self.ctx.settings.openai.default_model

    def _repo(self) -> Any:
        from server.repositories.subagents import SubagentRepository
        return SubagentRepository(self.db)

    # -------------------------------------------------------------- entry
    async def start(self, subagent_id: str, task: str, *, signoff: str = "none") -> None:
        row = await self._repo().get(subagent_id)
        if row is None:
            raise RuntimeError(f"coder {subagent_id} not found")
        state = CoderState.load(self._workspace(), subagent_id)
        if state is None:
            state = CoderState(
                subagent_id=subagent_id, task=task,
                parent_session_key=row["parent_session_key"],
                session_key=row["session_key"],
                workspace=str(self._workspace()),
                signoff=signoff if signoff in _SIGNOFF_RULES else "none")
            state.task_dir.mkdir(parents=True, exist_ok=True)
            state.save()
            from server.services.session_service import SessionService
            await SessionService(self.ctx).add_message(
                state.session_key, "user", task, channel="subagent")
        self._launch(state)

    def _launch(self, state: CoderState) -> None:
        existing = _running.get(state.subagent_id)
        if existing is not None and not existing.done():
            return
        t = asyncio.create_task(self._run(state), name=f"coder:{state.short}")
        _running[state.subagent_id] = t
        from server.services import subagent_service as ss
        ss._running_tasks[state.subagent_id] = t  # pyright: ignore[reportPrivateUsage]  # kill_subagent reaches it

    async def deliver(self, subagent_id: str, message: str) -> dict[str, Any]:
        """message_subagent for a coder. Live run → queued for the next tool
        boundary. Parked / finished / wrapped → appended and resumed."""
        state = CoderState.load(self._workspace(), subagent_id)
        if state is None:
            return {"ok": False, "error": "coder state not found"}
        from server.services.session_service import SessionService
        await SessionService(self.ctx).add_message(
            state.session_key, "user", f"[Bob] {message}", channel="subagent")
        live = _running.get(subagent_id)
        if live is not None and not live.done() and state.status in ("parked", "finished"):
            # The run is mid-way through parking/finishing: this message is
            # the answer, not steering — let the loop exit, then resume.
            await asyncio.wait({live}, timeout=30)
            state = CoderState.load(self._workspace(), subagent_id) or state
            live = _running.get(subagent_id)
        if live is not None and not live.done():
            state.push_inbox(message)
            return {"ok": True, "subagent_id": subagent_id, "status": "running",
                    "note": "delivered to the running coder at its next tool call"}
        messages = state.load_transcript()
        if state.pending_question is not None:
            kind = state.pending_question.get("kind")
            content = f"[Bob's answer to your {kind} question] {message}"
            skill = state.pending_question.get("skill")
            if kind == "approval" and skill:
                if plan_answer_approves(message):
                    if skill not in state.skill_unlocks:
                        state.skill_unlocks.append(skill)
                    content += (f"\n\n(Recorded as approval — you may now delete or overwrite "
                                f"files in skills/{skill}.)")
                else:
                    content += (f"\n\n(Not recorded as approval — leave the existing files in "
                                f"skills/{skill} alone; work alongside them or ask again.)")
                state.skill_lock_pending = None
            if kind == "plan_signoff":
                if plan_answer_approves(message):
                    state.plan_approved = True
                    content += "\n\n(Recorded as plan approval — file changes are unlocked.)"
                else:
                    content += ("\n\n(Not recorded as approval — revise the plan per the "
                                "answer and ask again, or ask what's missing.)")
            state.pending_question = None
        else:
            content = f"[Message from Bob] {message}"
        messages.append({"role": "user", "content": content})
        state.save_transcript(messages)
        state.status = "running"
        state.finished = None
        state.no_finish_nudges = 0
        state.save()
        await self._repo().set_status(subagent_id, "running", utcnow().isoformat())
        self._launch(state)
        return {"ok": True, "subagent_id": subagent_id, "status": "running",
                "note": "the coder resumed with your message"}

    async def resume_all(self) -> int:
        """Boot: continue every coder that was mid-run when the process died."""
        n = 0
        for row in await self._repo().list_by_type(agent_type="coder", status="running"):
            state = CoderState.load(self._workspace(), row["id"])
            if state is None:
                await self._repo().set_status(row["id"], "failed", utcnow().isoformat(),
                                              error="no checkpoint to resume from")
                continue
            if state.status in ("parked", "finished"):
                continue
            messages = state.load_transcript()
            if messages:
                messages.append({"role": "user", "content":
                                 "[System] Bob restarted while you were working. Continue "
                                 "from where you were — re-read any file before editing it "
                                 "(a command that was running when the restart happened "
                                 "may not have finished)."})
                state.save_transcript(messages)
            state.read_mtimes = {}
            state.save()
            logger.info("coder %s: resuming after restart", state.short)
            self._launch(state)
            n += 1
        return n

    # --------------------------------------------------------------- loop
    def _fresh_messages(self, state: CoderState) -> list[dict[str, Any]]:
        system = CODER_SYSTEM_PROMPT.format(
            task_dir=state.task_dir_rel,
            signoff_rule=_SIGNOFF_RULES.get(state.signoff, ""))
        return [{"role": "system", "content": system},
                {"role": "user", "content": f"Task from Bob:\n\n{state.task}"}]

    async def _progress(self, state: CoderState, text: str) -> None:
        await self._repo().set_progress(state.subagent_id, f"[progress] {text}",
                                        utcnow().isoformat())
        if self.ctx.event_bus:
            await self.ctx.event_bus.publish("subagent.progress", {
                "subagent_id": state.subagent_id, "text": text})

    async def _run(self, state: CoderState) -> None:
        try:
            await self._loop(state)
        except asyncio.CancelledError:
            state.status = "failed"
            state.save()
            raise
        except Exception as e:
            logger.exception("coder %s crashed", state.short)
            state.status = "failed"
            state.save()
            await self._repo().set_status(state.subagent_id, "failed", utcnow().isoformat(),
                                          error=f"coder crashed: {e}")
            from server.services.subagent_service import SubagentService
            await SubagentService(self.ctx)._notify_parent(  # pyright: ignore[reportPrivateUsage]
                state.subagent_id, f"ERROR: coder crashed: {e}", failed=True)
        finally:
            _running.pop(state.subagent_id, None)

    async def _loop(self, state: CoderState) -> None:
        from server.services.llm_dispatch import LLMDispatchService

        await self._repo().set_status(state.subagent_id, "running", utcnow().isoformat())
        messages = state.load_transcript() or self._fresh_messages(state)
        tools = make_coder_tools(self.ctx, state,
                                 on_progress=lambda t: self._progress(state, t))
        dispatch_id = str(uuid4())
        seg_start = time.time()

        async def _drain() -> list[dict[str, Any]]:
            return [{"role": "user", "content": f"[Message from Bob while you work] {m}"}
                    for m in state.drain_inbox()]

        async def _checkpoint(msgs: list[dict[str, Any]]) -> None:
            state.iterations += 1
            state.save_transcript(msgs)
            state.save()

        while True:
            if state.status in ("parked", "finished"):
                break
            spent = state.elapsed_s + (time.time() - seg_start)
            if state.iterations >= self.cfg.total_iterations or spent >= self.cfg.total_seconds:
                await self._wrap_up(state, messages,
                                    reason=f"budget reached ({state.iterations} tool rounds, "
                                           f"{int(spent // 60)} min)")
                return
            budget: dict[str, bool] = {}
            text = await LLMDispatchService(self.ctx).run_turn(
                messages, tools,
                model=self._model(),
                call_category="coder",
                session_key=state.session_key,
                dispatch_id=dispatch_id,
                max_iterations=self.cfg.segment_iterations,
                budget_stats=budget,
                should_stop=lambda: state.status in ("parked", "finished"),
                inject_messages=_drain,
                on_iteration=_checkpoint,
                quiet_budget=True,
                model_addendum=False,
            )
            state.segments += 1
            state.save_transcript(messages)
            state.save()

            if state.status == "finished":
                late = state.drain_inbox()
                if late:
                    # Bob wrote while the run was finishing — reopen so it's read.
                    messages.extend({"role": "user", "content":
                                     f"[Message from Bob while you work] {m}"} for m in late)
                    state.status, state.finished = "running", None
                    state.save()
                    continue
                await self._finalize(state)
                return
            if state.status == "parked":
                await self._park(state)
                return
            if not budget.get("hit_iteration_cap") and not budget.get("hit_wall_clock"):
                # The model ended the turn with text but no finish() call.
                if text.strip():
                    messages.append({"role": "assistant", "content": text})
                state.no_finish_nudges += 1
                if state.no_finish_nudges > 2:
                    state.finished = {"result": text.strip() or "(no result text)",
                                      "artifacts": []}
                    state.status = "finished"
                    state.save()
                    await self._finalize(state)
                    return
                messages.append({"role": "user", "content":
                                 "[System] Your run only ends when you call finish(result, "
                                 "artifacts). If the task is done, call finish now; if not, "
                                 "keep working. If you're blocked on a decision only Bob "
                                 "can make, use ask_bob."})
            if len(json.dumps(messages, default=str)) > self.cfg.compact_chars:
                messages = await self._compact(state, messages)

    # ------------------------------------------------------- compaction
    async def _compact(self, state: CoderState, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        from server.services.llm_dispatch import LLMDispatchService
        transcript = _render_for_summary(messages)
        prompt = [
            {"role": "system", "content":
             "You summarise a coding agent's session so it can continue with a fresh "
             "context. Write markdown: ## Done (concrete: files changed and why, commands "
             "run and results), ## Current state (what works, what fails, exact error "
             "messages), ## Next steps, ## Key facts (paths, names, decisions, gotchas). "
             "Be specific; omit nothing the agent would need to avoid redoing work."},
            {"role": "user", "content": f"Task:\n{state.task}\n\nSession so far:\n{transcript}"},
        ]
        try:
            summary = await LLMDispatchService(self.ctx).prompt(
                prompt, model=self._model(), call_category="coder_compact",
                session_key=state.session_key, max_tokens=4000)
        except Exception:
            logger.warning("coder %s: compaction failed — keeping transcript", state.short,
                           exc_info=True)
            return messages
        state.compactions += 1
        notes = state.task_dir / "NOTES.md"
        prior = notes.read_text(encoding="utf-8") if notes.is_file() else ""
        _write_atomic(notes, prior + f"\n\n# Compaction {state.compactions}\n\n{summary}\n")
        plan = "\n".join(f"- [{s['status']}] {s['step']}" for s in state.plan)
        fresh = self._fresh_messages(state)
        fresh[1]["content"] += (
            f"\n\n---\nYou have already been working on this. Your context was compacted; "
            f"here is where you are:\n\n{summary}\n\nPlan:\n{plan or '(none yet)'}\n\n"
            f"Full notes: {state.task_dir_rel}/NOTES.md. Re-read any file before "
            f"editing it. Continue.")
        state.read_mtimes = {}
        state.save_transcript(fresh)
        state.save()
        logger.info("coder %s: compacted (%d) → %d chars of notes", state.short,
                    state.compactions, len(summary))
        return fresh

    # -------------------------------------------------- pause / end
    async def _park(self, state: CoderState) -> None:
        from server.services.wake_service import wake_conversation
        q = state.pending_question or {}
        kind = q.get("kind", "clarify")
        guidance = {
            "clarify": ("Answer from what you know about this request (the chat, memory, "
                        "people). Ask the person only if you can't answer it yourself."),
            "plan_signoff": ("Check the plan against what was asked. If it's small and clearly "
                             "within the request, approve it yourself. If it changes code, "
                             "skills or config, or is costly, show it to the person and relay "
                             "their answer."),
            "approval": ("This is an irreversible or paid step. Ask the person and relay "
                         "their exact answer — never approve it yourself."),
        }.get(kind, "")
        await self._repo().set_status(state.subagent_id, "waiting_for_parent",
                                      utcnow().isoformat())
        await self._repo().set_progress(
            state.subagent_id, f"[waiting for your answer — {kind}] {q.get('question', '')[:300]}",
            utcnow().isoformat())
        content = (
            f"[Coder {state.short} asks — {kind}]\n{q.get('question', '')}\n\n"
            f"{guidance}\nReply to the coder with message_subagent(subagent_id="
            f"\"{state.short}\", message=<answer>). It is paused until you do. If you "
            f"only answered the coder and have nothing to tell this chat, finish with "
            f"NO_REPLY.")
        await wake_conversation(self.ctx, state.parent_session_key, content,
                                call_category="subagent_result", provenance="report",
                                metadata={"coder_id": state.subagent_id, "ask_kind": kind})
        logger.info("coder %s: parked on ask_bob (%s)", state.short, kind)

    async def _wrap_up(self, state: CoderState, messages: list[dict[str, Any]], *,
                       reason: str) -> None:
        done = [s["step"] for s in state.plan if s.get("status") == "done"]
        left = [s["step"] for s in state.plan if s.get("status") != "done"]
        result = (f"Stopped: {reason}. State is saved in {state.task_dir_rel}/ and the "
                  "coder can continue if you message it.\n"
                  + (f"Done: {'; '.join(done)}\n" if done else "")
                  + (f"Left: {'; '.join(left)}" if left else ""))
        state.finished = {"result": result, "artifacts": [], "wrapped": True}
        state.status = "finished"
        state.save()
        await self._finalize(state)

    async def _finalize(self, state: CoderState) -> None:
        from server.services.session_service import SessionService
        from server.services.subagent_service import SubagentService
        fin = state.finished or {"result": "(no result)", "artifacts": []}
        diff = state.combined_diff()
        changed = sorted(r for r in state.touched
                         if (Path(state.workspace) / r).exists() or state.touched[r])
        if diff:
            _write_atomic(state.task_dir / "changes.diff", diff)
        lines = [fin["result"]]
        if fin.get("artifacts"):
            lines.append("Artifacts (send these to the requester): " + ", ".join(fin["artifacts"]))
        if changed:
            lines.append(f"Files changed ({len(changed)}): " + ", ".join(changed[:20])
                         + (f" … +{len(changed) - 20}" if len(changed) > 20 else "")
                         + (f" — diff at {state.task_dir_rel}/changes.diff" if diff else ""))
        result_text = "\n\n".join(lines)
        await self._repo().store_result(
            state.subagent_id, result=result_text, claude_session_id="",
            cost_usd=0.0, now_iso=utcnow().isoformat())
        await SessionService(self.ctx).add_message(
            state.session_key, "assistant", result_text, channel="subagent")
        await SubagentService(self.ctx)._notify_parent(  # pyright: ignore[reportPrivateUsage]
            state.subagent_id, result_text)
        logger.info("coder %s finished: %d tool rounds, %d segment(s), %d compaction(s), "
                    "%d file(s) changed", state.short, state.iterations, state.segments,
                    state.compactions, len(changed))


async def resume_coders(ctx: Any) -> int:
    try:
        return await CoderRunner(ctx).resume_all()
    except Exception:
        logger.exception("coder resume sweep failed")
        return 0
