# Coder: remaining cutover (plan)

**Status 2026-10-18:** P0–P3 implemented and folded into the reference docs
(`AGENTS.md` → Coder, `docs/datamodel.md` → Subagents → native coder rows).
What's left is the tail of P4 — delete this file when it's done.

## Evidence that gated the cutover

`server/evals/cases/coder_bench.py` (13 tasks: 8 everyday + 5 with hidden
tests / an answer only Bob has), one world per trial:

| Agent | Everyday (8, n=1) | Hard (5, n=2) |
|---|---|---|
| Coder + gpt-6-luna | 8/8 | 10/10 |
| Claude Code (CLI) | 8/8 | 8/10 — both misses: can't ask Bob |
| Coder + glm-5.3-flash | 8/8 | 7/10 |

Real-Bob end to end (`cap_coder_ask_bob_end_to_end`): Luna 2/2.
`delegation_routing` with the coder as default: Luna 24/24, GLM 15/24
(GLM's pre-existing level).

## Remaining

1. **Burn-in** with `BOB_CODER_DEFAULT=on`: watch `coder <id> finished` /
   `parked on ask_bob` / `budget reached` / `crashed` in the journal, and
   whether Bob ever needs `agent_type='claude'` explicitly.
2. **Then remove the Claude dependency:** delete `_run_claude` and the
   claude executor path in `subagent_service.py`, the Claude aliases'
   routing (all coding spellings → coder), `skill_dev_*` harness settings,
   `@anthropic-ai/claude-code` from the Dockerfile, and the
   `cap_subagent_end_to_end` scenario (replaced by the coder one).
3. Delete this file; record the outcome in `AGENTS.md`.
