"""Coder — Bob's native coding subagent (docs/coder-plan.md).

A coder runs on Bob's own harness: one continuous tool loop per task with a
plan file, compaction near the context limit, durable checkpoints (resumed
after a restart), and two-way traffic with the spawning conversation
(message_subagent lands at the next tool boundary; ask_bob parks the run
until Bob answers). Workspace only — no memory, no access to Bob's repo.
"""
