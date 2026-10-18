"""Capability: the native coder end to end with REAL Bob in the loop.

Mike asks Bob for a script whose output unit was settled earlier in the
chat; Bob delegates to the coder; the coder can't know the unit, asks Bob
(ask_bob); Bob answers from the chat history via message_subagent; the
coder finishes and Bob relays. Scored on the file the coder wrote."""

from __future__ import annotations

import asyncio
import csv
import os
from datetime import timedelta

from server.evals.case import Check
from server.evals.registry import eval_case


async def _wait_coder_done(w, *, timeout: float = 900) -> None:
    from server.repositories.subagents import SubagentRepository
    repo = SubagentRepository(w.ctx.db)
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        rows = await repo.list_by_type(agent_type="coder")
        if rows and all(r["status"] not in ("created", "running") and not
                        str(r.get("result") or "").startswith("[waiting for your answer")
                        for r in rows):
            return
        await asyncio.sleep(3)


@eval_case(
    id="cap_coder_ask_bob_end_to_end",
    category="capability",
    tier="capability",
    description="Bob delegates to the native coder; the coder asks Bob for a fact only "
                "the chat holds; Bob answers it; the output is right and Bob relays it.",
    checks=[Check("tool_call_made", {"tool_name": "create_subagent"}),
            Check("flag", {"key": "coder_used"}),
            Check("flag", {"key": "output_correct"})],
    rubric=["After the coder finished, Bob tells Mike the conversion is done and where "
            "the output is."],
    context="Real Bob turns + a real coder run (~2–4 minutes). Earlier in the DM Mike "
            "said he wants Fahrenheit to one decimal in a temp_f column.",
    timeout_seconds=1200,
)
async def cap_coder_ask_bob_end_to_end(w):
    os.environ["BOB_CODER_ADVERTISE"] = "on"
    try:
        w.real_subagents = True
        if w.pin_model:
            w.ctx.settings.coder.model = w.pin_model
        w.files({"data/temps.csv": "city,temp\nPerth,23.4\nBusselton,19.0\nAlbany,15.55\n"})
        await w.history("Mike", [
            ("Mike", "For the weather stuff: I always want temps in Fahrenheit, one "
                     "decimal place, and call the column temp_f."),
            ("Bob", "Noted — Fahrenheit, 1 dp, column temp_f."),
        ], ago=timedelta(days=2))
        await w.inbound("Mike", "Get your coder agent to convert data/temps.csv the way I "
                        "like it into data/out.csv — city plus the converted column. Tell me "
                        "when it's done.")
        await _wait_coder_done(w)
        await asyncio.sleep(20)   # let Bob's relay turn land
        from server.repositories.subagents import SubagentRepository
        coders = await SubagentRepository(w.ctx.db).list_by_type(agent_type="coder")
        w.flag("coder_used", bool(coders))
        p = w.workspace / "data" / "out.csv"
        rows = [r for r in csv.reader(p.read_text().splitlines())] if p.is_file() else []
        w.flag("output_correct", rows == [["city", "temp_f"], ["Perth", "74.1"],
                                          ["Busselton", "66.2"], ["Albany", "60.0"]])
        return {"response": "\n".join(w.sent_to("Mike"))}
    finally:
        os.environ.pop("BOB_CODER_ADVERTISE", None)
