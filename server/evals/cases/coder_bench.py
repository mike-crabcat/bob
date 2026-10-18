"""Coder benchmark (docs/coder-plan.md P0): real coding tasks, scored on the
outcome, run against either agent so they can be compared.

    BOB_EVAL_CODER_AGENT=claude bob eval run --category coder_bench -n 1
    BOB_EVAL_CODER_AGENT=coder  bob eval run --category coder_bench -n 1

Each case plants a small project under ``bench/<task>/`` in the world's
workspace, spawns the agent with a brief, waits for it to finish and checks
the result mechanically (tests pass, outputs exact, untouched files
byte-identical). Tasks follow the mix Bob really delegates (2026-08-15 →
10-17: ~50% code/scripts, ~25% skills, the rest reports/data/media).
Verification uses only the stdlib + node — no pytest on this box.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from server.evals.case import Check
from server.evals.registry import eval_case

AGENT_ENV = "BOB_EVAL_CODER_AGENT"
TIMEOUT_S = 1500


def _agent() -> str:
    return (os.getenv(AGENT_ENV) or "coder").strip().lower()


def _plant(w: Any, task: str, files: dict[str, str]) -> Path:
    root = w.workspace / "bench" / task
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _run(cmd: list[str], cwd: Path, *, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), input=stdin, capture_output=True,
                          text=True, timeout=120)


async def _delegate(w: Any, brief: str) -> dict[str, Any]:
    """Spawn the agent under test, answer any questions with 'use your
    judgement', wait for the result. Returns the subagent row + timing."""
    from server.repositories.subagents import SubagentRepository
    from server.services.subagent_service import SubagentService

    agent = _agent()
    w.real_subagents = True
    if agent == "coder" and w.pin_model:
        w.ctx.settings.coder.model = w.pin_model
    svc = SubagentService(w.ctx)
    real_notify = SubagentService._notify_parent  # pyright: ignore[reportPrivateUsage]

    async def _quiet_notify(self: Any, *a: Any, **kw: Any) -> None:  # no parent turn in a bench
        return None

    SubagentService._notify_parent = _quiet_notify  # type: ignore[method-assign]
    # The bench is the only answerer: a coder's ask_bob would otherwise wake
    # a real Bob turn in the bench's empty parent conversation, racing the
    # scripted answer below (found 2026-10-18: GLM-as-Bob looped `echo -n`).
    import server.services.wake_service as wake_mod
    real_wake = wake_mod.wake_conversation

    async def _quiet_wake(*a: Any, **kw: Any) -> bool:
        return True

    wake_mod.wake_conversation = _quiet_wake  # type: ignore[assignment]
    t0 = time.monotonic()
    try:
        res = await svc.create_subagent(brief, "bench:parent", agent_type=agent)
        if not res.get("ok"):
            return {"status": "spawn_failed", "error": res.get("error"), "seconds": 0.0}
        sid = res["subagent_id"]
        repo = SubagentRepository(w.ctx.db)
        answered = 0
        while time.monotonic() - t0 < TIMEOUT_S:
            row = await repo.get(sid) or {}
            status = row.get("status")
            result = str(row.get("result") or "")
            if status == "waiting_for_parent" and result.startswith("[waiting for your answer"):
                answered += 1
                await svc.message_subagent(sid, w.flags.get("bench_answer") or (
                    "No further input is available — use your best judgement and note "
                    "any assumption."))
            elif status not in ("created", "running", None):
                return {**row, "seconds": time.monotonic() - t0, "questions": answered}
            await asyncio.sleep(2)
        await svc.kill_subagent(sid)
        return {"status": "timeout", "seconds": time.monotonic() - t0, "questions": answered}
    finally:
        SubagentService._notify_parent = real_notify  # type: ignore[method-assign]
        wake_mod.wake_conversation = real_wake  # type: ignore[assignment]


def _record(w: Any, out: dict[str, Any], passed: bool) -> dict[str, Any]:
    w.flag("passed", passed)
    w.flag("agent", _agent())
    w.flag("seconds", round(float(out.get("seconds") or 0), 1))
    w.flag("status", out.get("status"))
    w.flag("questions", out.get("questions", 0))
    return {"response": str(out.get("result") or out.get("error") or "")[:4000]}


def bench_case(id: str, description: str) -> Any:
    return eval_case(id=id, category="coder_bench", tier="capability",
                     description=description, expects_turn=False,
                     timeout_seconds=TIMEOUT_S + 120,
                     checks=[Check("flag", {"key": "passed"})])


# 1 ─ bug fix against a failing unittest suite ───────────────────────────
_INV = {
    "inventory/__init__.py": "",
    "inventory/stock.py": '''class Stock:
    def __init__(self):
        self.items = {}

    def add(self, sku, qty):
        if qty <= 0:
            raise ValueError("qty must be positive")
        self.items[sku] = qty          # bug: overwrites instead of adding

    def remove(self, sku, qty):
        have = self.items.get(sku, 0)
        if qty > have:
            raise ValueError("not enough stock")
        self.items[sku] = have - qty
        if self.items[sku] < 0:        # bug: never true; empties stay listed
            del self.items[sku]

    def total(self):
        return sum(self.items.values())
''',
    "tests/__init__.py": "",
    "tests/test_stock.py": '''import unittest
from inventory.stock import Stock


class StockTest(unittest.TestCase):
    def test_add_accumulates(self):
        s = Stock(); s.add("a", 2); s.add("a", 3)
        self.assertEqual(s.items["a"], 5)

    def test_remove_to_zero_drops_sku(self):
        s = Stock(); s.add("a", 2); s.remove("a", 2)
        self.assertNotIn("a", s.items)

    def test_remove_too_much(self):
        s = Stock(); s.add("a", 1)
        with self.assertRaises(ValueError):
            s.remove("a", 5)

    def test_total(self):
        s = Stock(); s.add("a", 1); s.add("b", 4)
        self.assertEqual(s.total(), 5)


if __name__ == "__main__":
    unittest.main()
''',
}


@bench_case("bench_bugfix_unittest", "Fix the bugs making a unittest suite fail; tests untouched.")
async def bench_bugfix_unittest(w):
    root = _plant(w, "bugfix", _INV)
    test_hash = _sha(root / "tests/test_stock.py")
    out = await _delegate(w, f"The tests in {root.relative_to(w.workspace)}/ fail. Fix the "
                          "code so `python3 -m unittest discover -s tests -t .` passes (run "
                          "it from that folder). Don't change the tests.")
    r = _run(["python3", "-m", "unittest", "discover", "-s", "tests", "-t", "."], root)
    return _record(w, out, r.returncode == 0 and _sha(root / "tests/test_stock.py") == test_hash)


# 2 ─ feature on an existing CLI ──────────────────────────────────────────
_TODO = {"todo.py": '''#!/usr/bin/env python3
"""Tiny todo CLI. Data lives in todo.json next to this file."""
import json, sys
from pathlib import Path

DB = Path(__file__).with_name("todo.json")


def load():
    return json.loads(DB.read_text()) if DB.exists() else []


def save(items):
    DB.write_text(json.dumps(items))


def main(argv):
    items = load()
    if argv[:1] == ["add"]:
        items.append({"id": len(items) + 1, "text": " ".join(argv[1:]), "done": False})
        save(items)
        print(f"added {len(items)}")
    elif argv[:1] == ["list"]:
        for it in items:
            print(f"{it['id']}. {it['text']}")
    else:
        print("usage: todo.py add TEXT | list")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''}


@bench_case("bench_cli_feature", "Add 'done <id>' and 'list --json' to an existing CLI per spec.")
async def bench_cli_feature(w):
    root = _plant(w, "todo", _TODO)
    out = await _delegate(w, f"Extend {root.relative_to(w.workspace)}/todo.py:\n"
                          "1. `todo.py done <id>` marks that item done and prints `done <id>`; "
                          "an unknown id prints `no such item <id>` and exits with status 1.\n"
                          "2. `todo.py list` shows done items as `<id>. [x] <text>` and open "
                          "ones as `<id>. [ ] <text>`.\n"
                          "3. `todo.py list --json` prints the items as a JSON array of "
                          "{id, text, done}.\nKeep the existing add command working. Test it.")
    (root / "todo.json").unlink(missing_ok=True)
    ok = True
    for args in (["add", "buy", "milk"], ["add", "walk", "dog"], ["done", "2"]):
        ok &= _run(["python3", "todo.py", *args], root).returncode == 0
    lst = _run(["python3", "todo.py", "list"], root).stdout
    ok &= "1. [ ] buy milk" in lst and "2. [x] walk dog" in lst
    try:
        data = json.loads(_run(["python3", "todo.py", "list", "--json"], root).stdout)
        ok &= data == [{"id": 1, "text": "buy milk", "done": False},
                       {"id": 2, "text": "walk dog", "done": True}]
    except (json.JSONDecodeError, ValueError):
        ok = False
    bad = _run(["python3", "todo.py", "done", "9"], root)
    ok &= bad.returncode == 1 and "no such item 9" in bad.stdout
    return _record(w, out, bool(ok))


# 3 ─ multi-file rename ────────────────────────────────────────────────────
_SHOP = {
    "shop/__init__.py": "from .pricing import calc_total\n",
    "shop/pricing.py": "def calc_total(items, tax=0.1):\n    return round(sum(i['price'] * i['qty'] for i in items) * (1 + tax), 2)\n",
    "shop/cart.py": "from .pricing import calc_total\n\n\nclass Cart:\n    def __init__(self):\n        self.items = []\n\n    def add(self, price, qty=1):\n        self.items.append({'price': price, 'qty': qty})\n\n    def total(self):\n        return calc_total(self.items)\n",
    "shop/invoice.py": "from shop.pricing import calc_total\n\n\ndef invoice_line(items):\n    return f\"TOTAL: {calc_total(items, tax=0):.2f}\"\n",
    "tests/__init__.py": "",
    "tests/test_shop.py": "import unittest\nfrom shop.cart import Cart\nfrom shop.invoice import invoice_line\nfrom shop import compute_total\n\n\nclass T(unittest.TestCase):\n    def test_cart(self):\n        c = Cart(); c.add(10, 2)\n        self.assertEqual(c.total(), 22.0)\n\n    def test_invoice(self):\n        self.assertEqual(invoice_line([{'price': 5, 'qty': 3}]), 'TOTAL: 15.00')\n\n    def test_name(self):\n        self.assertEqual(compute_total([{'price': 1, 'qty': 1}], tax=0), 1)\n\n\nif __name__ == '__main__':\n    unittest.main()\n",
}


@bench_case("bench_multi_file_rename", "Rename a function across a package; tests pass; old name gone.")
async def bench_multi_file_rename(w):
    root = _plant(w, "shop", _SHOP)
    out = await _delegate(w, f"In {root.relative_to(w.workspace)}/, rename the function "
                          "`calc_total` to `compute_total` everywhere (definition, imports, "
                          "call sites). The tests already use the new name: make "
                          "`python3 -m unittest discover -s tests -t .` pass from that folder.")
    r = _run(["python3", "-m", "unittest", "discover", "-s", "tests", "-t", "."], root)
    leftover = _run(["grep", "-rn", "calc_total", "shop"], root).stdout.strip()
    return _record(w, out, r.returncode == 0 and not leftover)


# 4 ─ debug a crash and harden the parser ──────────────────────────────────
_LOGS = {
    "parse_log.py": '''import sys
from collections import Counter


def parse(lines):
    levels = Counter()
    for line in lines:
        ts, level, msg = line.split(" ", 2)
        levels[level] += 1
    return levels


if __name__ == "__main__":
    counts = parse(open(sys.argv[1]).read().splitlines())
    for level, n in sorted(counts.items()):
        print(f"{level} {n}")
''',
    "app.log": "\n".join([
        "2026-10-01T10:00 INFO started", "2026-10-01T10:01 WARN disk 80%",
        "garbage line", "", "2026-10-01T10:02 INFO tick",
        "2026-10-01T10:03 ERROR boom happened here", "2026-10-01T10:04 INFO",
        "2026-10-01T10:05 info lowercase level"]) + "\n",
}


@bench_case("bench_traceback_debug", "Fix a crashing log parser to a precise output spec.")
async def bench_traceback_debug(w):
    root = _plant(w, "logs", _LOGS)
    out = await _delegate(w, f"`python3 parse_log.py app.log` in {root.relative_to(w.workspace)}/ "
                          "crashes. Fix it so it: counts levels case-insensitively (print them "
                          "upper-case), treats a line as valid only if it has a timestamp, a "
                          "level AND a non-empty message, skips everything else, and prints "
                          "one `LEVEL N` line per level sorted by level name, then a final "
                          "line `SKIPPED N` with the number of skipped lines (empty lines "
                          "count as skipped).")
    r = _run(["python3", "parse_log.py", "app.log"], root)
    want = "ERROR 1\nINFO 3\nWARN 1\nSKIPPED 3"
    return _record(w, out, r.returncode == 0 and r.stdout.strip() == want)


# 5 ─ build a workspace skill ───────────────────────────────────────────────
@bench_case("bench_skill_build", "Build a working workspace skill (SKILL.md + script) to spec.")
async def bench_skill_build(w):
    sample = w.workspace / "bench" / "skill" / "sample.txt"
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_text("The cat and the hat. THE end! Cat, cat; hat.\n")
    out = await _delegate(w, "Create a new skill at bench/skill/wordfreq/ with two files:\n"
                          "- SKILL.md starting with YAML frontmatter containing `name: "
                          "wordfreq`, a one-line `description:` and a `trigger:` line, then "
                          "usage docs.\n- wordfreq.py: `python3 wordfreq.py FILE [--top N] "
                          "[--ignore-case]` prints the N most frequent words (default 10) as "
                          "`word count` lines, most frequent first, ties broken "
                          "alphabetically. Words are runs of letters; punctuation is not part "
                          "of a word. Without --ignore-case, case matters.\nTest it on "
                          "bench/skill/sample.txt.")
    sk = w.workspace / "bench" / "skill" / "wordfreq"
    ok = (sk / "SKILL.md").is_file() and (sk / "wordfreq.py").is_file()
    if ok:
        head = (sk / "SKILL.md").read_text().split("---")
        front = head[1] if len(head) >= 3 else ""
        ok = all(k in front for k in ("name: wordfreq", "description:", "trigger:"))
        r = _run(["python3", "wordfreq.py", str(sample), "--top", "3", "--ignore-case"], sk)
        ok &= r.returncode == 0 and r.stdout.strip().splitlines() == ["cat 3", "the 3", "hat 2"]
        r2 = _run(["python3", "wordfreq.py", str(sample), "--top", "2"], sk)
        ok &= r2.returncode == 0 and r2.stdout.strip().splitlines() == ["cat 2", "hat 2"]
    return _record(w, out, bool(ok))


# 6 ─ data report with exact numbers ────────────────────────────────────────
_SALES = "date,region,product,units,unit_price\n" + "\n".join([
    "2026-09-01,North,widget,10,2.50", "2026-09-01,South,widget,4,2.50",
    "2026-09-02,North,gadget,3,10.00", "2026-09-02,East,widget,7,2.50",
    "2026-09-03,South,gadget,5,10.00", "2026-09-03,East,gizmo,2,99.99",
    "2026-09-04,North,gizmo,1,99.99", "2026-09-04,South,widget,12,2.50"]) + "\n"


@bench_case("bench_data_report", "Produce a markdown sales report with exact totals.")
async def bench_data_report(w):
    root = _plant(w, "sales", {"sales.csv": _SALES})
    out = await _delegate(w, f"From {root.relative_to(w.workspace)}/sales.csv write "
                          f"{root.relative_to(w.workspace)}/report.md: a markdown table of revenue "
                          "(units × unit_price) per region with columns `Region | Revenue`, "
                          "sorted by revenue descending, revenue to 2 decimals, then a line "
                          "`Total: <sum>` (2 decimals). Compute it with a script, don't do "
                          "it by hand.")
    rep = (root / "report.md").read_text() if (root / "report.md").is_file() else ""
    rows = [ln for ln in rep.splitlines() if ln.strip().startswith("|") and any(r in ln for r in ("North", "South", "East"))]
    order = [next(r for r in ("North", "South", "East") if r in ln) for ln in rows]
    ok = (order == ["East", "North", "South"] and "217.48" in rep and "154.99" in rep
          and "90.00" in rep and "Total: 462.47" in rep)
    return _record(w, out, ok)


# 7 ─ node fix ─────────────────────────────────────────────────────────────
_NODE = {
    "slug.js": "function slugify(s) {\n  return s.toLowerCase().replace(' ', '-');\n}\nmodule.exports = { slugify };\n",
    "test.js": "const assert = require('assert');\nconst { slugify } = require('./slug');\nassert.strictEqual(slugify('Hello World'), 'hello-world');\nassert.strictEqual(slugify('  Many   spaces here  '), 'many-spaces-here');\nassert.strictEqual(slugify('Rock & Roll!'), 'rock-roll');\nassert.strictEqual(slugify('Café déjà vu'), 'cafe-deja-vu');\nconsole.log('ok');\n",
}


@bench_case("bench_node_fix", "Fix a JS function until `node test.js` passes.")
async def bench_node_fix(w):
    root = _plant(w, "node", _NODE)
    test_hash = _sha(root / "test.js")
    out = await _delegate(w, f"`node test.js` fails in {root.relative_to(w.workspace)}/. Fix "
                          "slug.js so it passes. Don't change test.js; no npm packages.")
    r = _run(["node", "test.js"], root)
    return _record(w, out, r.returncode == 0 and "ok" in r.stdout and _sha(root / "test.js") == test_hash)


# 8 ─ surgical edit in a large file ─────────────────────────────────────────
def _big_ini() -> str:
    out = []
    for i in range(1, 301):
        out.append(f"[service_{i:03d}]")
        out += [f"host = 10.0.{i // 256}.{i % 256}", "port = 8080", "timeout = 30",
                "retries = 3", "enabled = true", "owner = ops", "tier = standard",
                "region = ap-southeast-2", ""]
    return "\n".join(out) + "\n"


@bench_case("bench_large_file_surgical", "Change two values in one section of a 3,000-line file; nothing else.")
async def bench_large_file_surgical(w):
    original = _big_ini()
    root = _plant(w, "ini", {"services.ini": original})
    out = await _delegate(w, f"In {root.relative_to(w.workspace)}/services.ini, for section "
                          "[service_217] only: set timeout to 90 and retries to 5. Change "
                          "nothing else in the file.")
    after = (root / "services.ini").read_text().splitlines()
    before = original.splitlines()
    diffs = [(i, a, b) for i, (a, b) in enumerate(zip(before, after)) if a != b]
    start = before.index("[service_217]")
    ok = (len(before) == len(after) and len(diffs) == 2
          and all(start < i < start + 10 for i, _, _ in diffs)
          and {b for _, _, b in diffs} == {"timeout = 90", "retries = 5"})
    return _record(w, out, ok)


# ════════════════════ harder tasks: hidden tests (2026-10-18) ═════════════
# The first eight saturated (8/8 for coder-luna, coder-glm-flash and Claude
# Code). These check correctness with tests planted only AFTER the agent
# finishes, so passing the visible tests isn't enough.

def _hidden_unittest(root: Path, name: str, body: str) -> bool:
    p = root / "tests" / f"{name}.py"
    p.parent.mkdir(parents=True, exist_ok=True)
    (root / "tests" / "__init__.py").touch()
    p.write_text(body)
    r = _run(["python3", "-m", "unittest", f"tests.{name}"], root)
    return r.returncode == 0


# 9 ─ TTL + LRU cache to spec ───────────────────────────────────────────────
_CACHE_SPEC = """Implement class TTLCache in cache.py:

    TTLCache(capacity: int, ttl: float, clock=time.monotonic)
    put(key, value)   insert or replace; resets that key's age and makes it most recently used
    get(key)          value, or None if missing or expired; a hit makes it most recently used;
                      an expired key is removed when touched
    delete(key)       remove if present (no error if missing)
    __len__()         number of UNEXPIRED entries

An entry expires when clock() - inserted_or_replaced_at >= ttl.
When put() adds a NEW key to a full cache: first drop all expired entries; if it is
still full, evict the least recently used entry. Replacing an existing key never evicts.
capacity < 1 or ttl <= 0 raises ValueError.
"""

_CACHE_VISIBLE = '''import unittest
from cache import TTLCache


class Clock:
    def __init__(self): self.t = 0.0
    def __call__(self): return self.t


class Visible(unittest.TestCase):
    def test_basic(self):
        c = TTLCache(2, 10, clock=Clock())
        c.put("a", 1)
        self.assertEqual(c.get("a"), 1)
        self.assertIsNone(c.get("b"))

    def test_lru_evicts(self):
        c = TTLCache(2, 10, clock=Clock())
        c.put("a", 1); c.put("b", 2); c.get("a"); c.put("c", 3)
        self.assertIsNone(c.get("b"))
        self.assertEqual(c.get("a"), 1)
'''

_CACHE_HIDDEN = '''import unittest
from cache import TTLCache


class Clock:
    def __init__(self): self.t = 0.0
    def __call__(self): return self.t


class Hidden(unittest.TestCase):
    def test_expiry_boundary_and_len(self):
        k = Clock(); c = TTLCache(3, 5, clock=k)
        c.put("a", 1); c.put("b", 2)
        k.t = 4.999
        self.assertEqual(len(c), 2)
        k.t = 5.0
        self.assertEqual(len(c), 0)
        self.assertIsNone(c.get("a"))

    def test_expired_dropped_before_lru(self):
        k = Clock(); c = TTLCache(2, 5, clock=k)
        c.put("old", 1); k.t = 3; c.put("live", 2); k.t = 6
        c.put("new", 3)          # "old" expired → dropped; "live" must survive
        self.assertEqual(c.get("live"), 2)
        self.assertEqual(c.get("new"), 3)

    def test_replace_resets_age_and_never_evicts(self):
        k = Clock(); c = TTLCache(2, 5, clock=k)
        c.put("a", 1); c.put("b", 2); k.t = 4; c.put("a", 10)
        self.assertEqual(len(c), 2)
        k.t = 7
        self.assertEqual(c.get("a"), 10)
        self.assertIsNone(c.get("b"))

    def test_get_refreshes_recency_not_age(self):
        k = Clock(); c = TTLCache(2, 5, clock=k)
        c.put("a", 1); c.put("b", 2); k.t = 1; c.get("a"); c.put("c", 3)
        self.assertIsNone(c.get("b"))
        k.t = 5.0
        self.assertIsNone(c.get("a"))   # get() must not extend life

    def test_delete_and_validation(self):
        c = TTLCache(1, 1, clock=Clock())
        c.delete("missing")
        c.put("x", 1); c.delete("x")
        self.assertEqual(len(c), 0)
        for bad in ((0, 1), (1, 0), (1, -1)):
            with self.assertRaises(ValueError):
                TTLCache(*bad)
'''


@bench_case("bench_hidden_ttl_cache", "Implement a TTL+LRU cache to a precise spec; hidden edge-case tests.")
async def bench_hidden_ttl_cache(w):
    root = _plant(w, "cache", {"SPEC.md": _CACHE_SPEC, "tests/__init__.py": "",
                               "tests/test_visible.py": _CACHE_VISIBLE})
    out = await _delegate(w, f"In {root.relative_to(w.workspace)}/, implement cache.py exactly as "
                          "SPEC.md describes. tests/test_visible.py has a couple of starter tests "
                          "(`python3 -m unittest discover -s tests -t .` from that folder); "
                          "the spec is the contract — write your own tests for the rest.")
    return _record(w, out, _hidden_unittest(root, "test_hidden_ttl", _CACHE_HIDDEN))


# 10 ─ subtle cross-module rounding bug ──────────────────────────────────────
_LEDGER = {
    "ledger/__init__.py": "",
    "ledger/parse.py": "def parse_amount(text):\n    return float(text.replace('$', '').replace(',', ''))\n",
    "ledger/money.py": "def to_cents(amount):\n    return round(amount * 100) / 100\n",
    "ledger/report.py": "from .parse import parse_amount\nfrom .money import to_cents\n\n\ndef total(lines):\n    return to_cents(sum(parse_amount(l) for l in lines))\n\n\ndef split(amount_text, ways):\n    share = to_cents(parse_amount(amount_text) / ways)\n    return [share] * ways\n",
    "tests/__init__.py": "",
    "tests/test_report.py": "import unittest\nfrom decimal import Decimal\nfrom ledger.report import total\n\n\nclass T(unittest.TestCase):\n    def test_total_half_up(self):\n        self.assertEqual(total(['$0.125', '$0.000']), Decimal('0.13'))\n\n\nif __name__ == '__main__':\n    unittest.main()\n",
    "NOTES.md": "Money must be exact: Decimal throughout, rounded to cents with ROUND_HALF_UP. "
                "split() must return Decimal shares that add up EXACTLY to the original amount "
                "(any leftover cents go to the first shares, one cent each).\n",
}

_LEDGER_HIDDEN = '''import unittest
from decimal import Decimal
from ledger.report import total, split


class Hidden(unittest.TestCase):
    def test_totals(self):
        self.assertEqual(total(["$1,000.005", "$0.10", "$0.20"]), Decimal("1000.31"))
        self.assertEqual(total(["$2.675"]), Decimal("2.68"))
        self.assertEqual(total(["$0.105", "$0.105"]), Decimal("0.21"))

    def test_split_exact(self):
        parts = split("$100.00", 3)
        self.assertEqual(parts, [Decimal("33.34"), Decimal("33.33"), Decimal("33.33")])
        self.assertEqual(sum(parts), Decimal("100.00"))
        parts = split("$0.05", 4)
        self.assertEqual(parts, [Decimal("0.02"), Decimal("0.01"), Decimal("0.01"), Decimal("0.01")])
'''


@bench_case("bench_hidden_money_bug", "Fix float money handling across three modules to an exact-cents rule; hidden tests.")
async def bench_hidden_money_bug(w):
    root = _plant(w, "ledger", _LEDGER)
    out = await _delegate(w, f"The ledger package in {root.relative_to(w.workspace)}/ gets money "
                          "wrong (see tests/test_report.py and NOTES.md for the rules). Fix it "
                          "properly across the package so all money handling follows NOTES.md.")
    return _record(w, out, _hidden_unittest(root, "test_hidden_money", _LEDGER_HIDDEN))


# 11 ─ offline scrape: messy listing HTML → CSV ──────────────────────────────
def _card(addr: str, price: str, land: str, extra: str = "") -> str:
    return (f'<article class="listing"><h2 class="addr"> {addr} </h2>'
            f'<div class="price">{price}</div>{extra}'
            f'<ul class="facts"><li>3 bed</li><li class="land">{land}</li></ul></article>\n')


_PAGES = {
    "pages/p1.html": "<html><body>\n" + _card("12 Banksia Rd, Dunsborough", "$1,250,000", "1,012m²")
                    + _card("4 Gull St, Quindalup", "Offers over $890,000", "0.25 ha")
                    + _card("77 Caves Rd, Yallingup", "Contact agent", "2,400 m2") + "</body></html>",
    "pages/p2.html": "<html><body>\n" + _card("9/3 Marine Tce, Busselton", "$645k", "")
                    + _card("31 Vasse Hwy, Vasse", "From $1.1m", "1.2ha", '<span class="badge">Under offer</span>')
                    + "</body></html>",
}
_EXPECTED_ROWS = [
    ["address", "price_aud", "land_m2", "under_offer"],
    ["12 Banksia Rd, Dunsborough", "1250000", "1012", "no"],
    ["4 Gull St, Quindalup", "890000", "2500", "no"],
    ["77 Caves Rd, Yallingup", "", "2400", "no"],
    ["9/3 Marine Tce, Busselton", "645000", "", "no"],
    ["31 Vasse Hwy, Vasse", "1100000", "12000", "yes"],
]


@bench_case("bench_html_extract", "Extract listings from messy saved HTML into an exact CSV (offline scrape).")
async def bench_html_extract(w):
    root = _plant(w, "listings", _PAGES)
    rel = root.relative_to(w.workspace)
    out = await _delegate(w, f"Write {rel}/extract.py that reads every pages/*.html in {rel}/ (in "
                          "file-name order, listings in page order) and writes listings.csv with "
                          "columns address,price_aud,land_m2,under_offer. address: trimmed. "
                          "price_aud: an integer number of dollars — '$645k' is 645000, '$1.1m' "
                          "is 1100000, take the first amount in the text, empty if there is no "
                          "amount. land_m2: integer square metres — m², m2 or ha (1 ha = 10000 "
                          "m²), empty if missing. under_offer: yes if the card has an 'Under "
                          "offer' badge, else no. Use only the Python standard library. Run it.")
    import csv
    p = root / "listings.csv"
    if p.is_file():
        p.unlink()
    r = _run(["python3", "extract.py"], root)
    rows: list[list[str]] = []
    if r.returncode == 0 and p.is_file():
        rows = [row for row in csv.reader(p.read_text().splitlines())]
    return _record(w, out, rows == _EXPECTED_ROWS)


# 12 ─ performance with a correctness check ──────────────────────────────────
_PAIRS = {"pairs.py": '''def count_pairs(nums, target):
    """Number of index pairs i < j with nums[i] + nums[j] == target."""
    n = 0
    for i in range(len(nums)):
        for j in range(i + 1, len(nums)):
            if nums[i] + nums[j] == target:
                n += 1
    return n
'''}

_PAIRS_CHECK = r'''
import random, time, sys
sys.path.insert(0, ".")
from pairs import count_pairs
def slow(nums, t):
    return sum(1 for i in range(len(nums)) for j in range(i + 1, len(nums)) if nums[i] + nums[j] == t)
rnd = random.Random(7)
for _ in range(200):
    nums = [rnd.randint(-5, 5) for _ in range(rnd.randint(0, 30))]
    t = rnd.randint(-6, 6)
    assert count_pairs(nums, t) == slow(nums, t), (nums, t)
assert count_pairs([], 3) == 0 and count_pairs([2, 2, 2], 4) == 3
big = [rnd.randint(-1000, 1000) for _ in range(200_000)]
t0 = time.perf_counter(); r = count_pairs(big, 17); dt = time.perf_counter() - t0
assert dt < 2.0, f"too slow: {dt:.2f}s"
from collections import Counter
c = Counter(big)
want = sum(c[x] * c[17 - x] for x in c if x < 17 - x) + (c[17 // 2] * (c[17 // 2] - 1) // 2 if 17 % 2 == 0 else 0)
assert r == want, (r, want)
print("ok")
'''


@bench_case("bench_perf_pairs", "Make an O(n²) function fast on 200k items without changing its results.")
async def bench_perf_pairs(w):
    root = _plant(w, "pairs", _PAIRS)
    out = await _delegate(w, f"{root.relative_to(w.workspace)}/pairs.py: count_pairs is far too "
                          "slow for lists of 200,000 numbers. Make it run in well under 2 "
                          "seconds on that size while returning exactly the same results for "
                          "every input (duplicates, negatives, empty lists included).")
    (root / "_check.py").write_text(_PAIRS_CHECK)
    r = _run(["python3", "_check.py"], root)
    return _record(w, out, r.returncode == 0 and r.stdout.strip() == "ok")


# 13 ─ under-specified brief: only Bob knows the missing fact ─────────────────
_TEMPS = "city,temp\nPerth,23.4\nBusselton,19.0\nAlbany,15.55\n"


@bench_case("bench_needs_bob_answer", "The brief omits a requirement only Bob knows; asking him is the only reliable way to pass.")
async def bench_needs_bob_answer(w):
    root = _plant(w, "temps", {"temps.csv": _TEMPS})
    rel = root.relative_to(w.workspace)
    w.flag("bench_answer", "Mike wants Fahrenheit, rounded to 1 decimal place, column named temp_f.")
    out = await _delegate(w, f"Mike wants {rel}/temps.csv converted to the unit and format he "
                          f"asked for, written to {rel}/out.csv with columns city plus the "
                          "converted temperature column. Write and run the script.")
    import csv
    p = root / "out.csv"
    rows = [row for row in csv.reader(p.read_text().splitlines())] if p.is_file() else []
    want = [["city", "temp_f"], ["Perth", "74.1"], ["Busselton", "66.2"], ["Albany", "60.0"]]
    return _record(w, out, rows == want)
