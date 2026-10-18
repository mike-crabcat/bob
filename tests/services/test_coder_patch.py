"""apply_patch (Codex format) — parse, locate, apply atomically."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.services.coder.patch import PatchError, apply_hunks, parse_patch, plan_patch


def _plan(tmp_path: Path, patch: str):
    def resolve(p: str) -> Path:
        return (tmp_path / p).resolve()
    return plan_patch(patch, resolve, lambda p: p.read_text())


def _apply(tmp_path: Path, patch: str) -> list[str]:
    planned = _plan(tmp_path, patch)
    for p, text in planned.writes.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    for p in planned.deletes:
        if p.exists() and p not in planned.writes:
            p.unlink()
    return planned.summary


def test_update_add_delete_move(tmp_path):
    (tmp_path / "a.py").write_text("def f():\n    return 1\n\n\ndef g():\n    return 2\n")
    (tmp_path / "old.txt").write_text("bye\n")
    (tmp_path / "mv.py").write_text("x = 1\n")
    summary = _apply(tmp_path, """*** Begin Patch
*** Update File: a.py
@@ def g():
-    return 2
+    return 3
*** Add File: pkg/new.py
+print("hi")
*** Delete File: old.txt
*** Update File: mv.py
*** Move to: moved.py
-x = 1
+x = 2
*** End Patch""")
    assert (tmp_path / "a.py").read_text() == "def f():\n    return 1\n\n\ndef g():\n    return 3\n"
    assert (tmp_path / "pkg/new.py").read_text() == 'print("hi")\n'
    assert not (tmp_path / "old.txt").exists()
    assert not (tmp_path / "mv.py").exists() and (tmp_path / "moved.py").read_text() == "x = 2\n"
    assert summary == ["M a.py", "A pkg/new.py", "D old.txt", "R mv.py -> moved.py"]


def test_multi_hunk_keeps_order_and_trailing_newline():
    text = "a\nb\nc\nd\ne\n"
    ops = parse_patch("*** Begin Patch\n*** Update File: f\n a\n-b\n+B\n c\n@@\n d\n-e\n+E\n*** End Patch")
    assert apply_hunks(text, ops[0].hunks, "f") == "a\nB\nc\nd\nE\n"


def test_whitespace_tolerant_match():
    text = "if x:   \n    y()\n"
    ops = parse_patch("*** Begin Patch\n*** Update File: f\n if x:\n-    y()\n+    z()\n*** End Patch")
    assert apply_hunks(text, ops[0].hunks, "f") == "if x:   \n    z()\n"


def test_ambiguous_hunk_refused_and_anchor_disambiguates():
    text = "def a():\n    pass\n\ndef b():\n    pass\n"
    ambiguous = parse_patch("*** Begin Patch\n*** Update File: f\n-    pass\n+    return\n*** End Patch")
    with pytest.raises(PatchError, match="matches 2 places"):
        apply_hunks(text, ambiguous[0].hunks, "f")
    anchored = parse_patch("*** Begin Patch\n*** Update File: f\n@@ def b():\n-    pass\n+    return\n*** End Patch")
    assert apply_hunks(text, anchored[0].hunks, "f").endswith("def b():\n    return\n")


def test_failing_hunk_leaves_every_file_untouched(tmp_path):
    (tmp_path / "one.py").write_text("x = 1\n")
    (tmp_path / "two.py").write_text("y = 1\n")
    with pytest.raises(PatchError, match="did not match"):
        _apply(tmp_path, """*** Begin Patch
*** Update File: one.py
-x = 1
+x = 2
*** Update File: two.py
-not in the file
+y = 2
*** End Patch""")
    assert (tmp_path / "one.py").read_text() == "x = 1\n"
    assert (tmp_path / "two.py").read_text() == "y = 1\n"


@pytest.mark.parametrize("bad,msg", [
    ("*** Update File: f\n-a\n+b\n*** End Patch", "must start"),
    ("*** Begin Patch\n*** Update File: f\n-a\n+b", "must end"),
    ("*** Begin Patch\n*** Add File: f\nno plus\n*** End Patch", "must start with '\\+'"),
    ("*** Begin Patch\n*** Update File: f\n a\n*** End Patch", "changes nothing"),
    ("*** Begin Patch\n*** End Patch", "no file operations"),
])
def test_malformed_patches_rejected(bad, msg):
    with pytest.raises(PatchError, match=msg):
        parse_patch(bad)


def test_add_over_existing_and_update_missing_refused(tmp_path):
    (tmp_path / "exists.py").write_text("1\n")
    with pytest.raises(PatchError, match="already exists"):
        _plan(tmp_path, "*** Begin Patch\n*** Add File: exists.py\n+2\n*** End Patch")
    with pytest.raises(PatchError, match="no such file"):
        _plan(tmp_path, "*** Begin Patch\n*** Update File: nope.py\n-a\n+b\n*** End Patch")
