"""Regression tests for #1137: a schema rejection should teach, not just diagnose.

The measured fault: a caller flattened ONE edit to the top level --
``{"path": ..., "action": ..., "old_text": ...}`` with no ``edits`` array -- and the
validator correctly reported ``missing required edits[0].path; unexpected parameter path``.
That sentence names the key placement and shows no way out of it, so the same wrong shape
came back thirteen times in thirty-one minutes.

Nothing here changes what a VALID patch does; the last test is the control that says so.
"""

from __future__ import annotations

import asyncio
import json

from nanobot.agent.tools.apply_patch import ApplyPatchTool
from nanobot.agent.tools.file_state import FileStates
from nanobot.agent.tools.registry import ToolRegistry


def _registry(tmp_path, file_states: FileStates | None = None) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(ApplyPatchTool(workspace=tmp_path, file_states=file_states or FileStates()))
    return registry


def _valid_edits() -> list[dict[str, object]]:
    return [
        {
            "path": "calc.py",
            "action": "replace",
            "old_text": "    return a + b",
            "new_text": "    return a - b",
        }
    ]


def test_wrong_envelope_is_still_rejected_and_now_teaches_the_shape(tmp_path):
    """The ticket's own measured shape: one edit flattened to the top level."""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    registry = _registry(tmp_path)

    result = asyncio.run(
        registry.execute(
            "apply_patch",
            {"path": "calc.py", "action": "replace", "old_text": "x", "new_text": "y"},
        )
    )

    text = str(result)
    assert getattr(result, "is_error", False)
    # the diagnosis is unchanged, so nothing that relied on it breaks
    assert "missing required edits" in text
    assert "unexpected parameter path" in text
    # and the correction is there
    assert "received keys: action, new_text, old_text, path" in text
    assert "edits: absent" in text
    assert "`path` goes INSIDE it" in text
    assert '"edits": [{"path": "some/file.py"' in text
    # a first rejection does not pretend to remember a template it has never seen
    assert "last ACCEPTED" not in text
    # and the file is untouched
    assert (tmp_path / "calc.py").read_text() == "def add(a, b):\n    return a + b\n"


def test_edit_missing_its_path_is_reported_where_the_ticket_quoted_it(tmp_path):
    """`edits` present but an item without `path` -- the `edits[0].path` form."""
    registry = _registry(tmp_path)

    result = asyncio.run(
        registry.execute(
            "apply_patch",
            {"edits": [{"action": "replace", "old_text": "x", "new_text": "y"}]},
        )
    )

    text = str(result)
    assert getattr(result, "is_error", False)
    assert "missing required edits[0].path" in text
    assert "edits[0] keys: action, new_text, old_text" in text
    assert "`path` goes INSIDE it" in text


def test_wrong_nesting_shows_the_inner_keys(tmp_path):
    """`path` beside `edits` is one shape; `path` inside a NON-object is another, and both teach."""
    registry = _registry(tmp_path)

    result = asyncio.run(registry.execute("apply_patch", {"edits": ["calc.py"]}))

    text = str(result)
    assert getattr(result, "is_error", False)
    assert "edits[0] is str, not an object" in text
    assert "`path` goes INSIDE it" in text


def test_second_rejection_returns_this_sessions_last_accepted_payload(tmp_path):
    """Accept once, then reject twice: the SECOND rejection carries the caller's own working shape."""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    registry = _registry(tmp_path)

    accepted = asyncio.run(registry.execute("apply_patch", {"edits": _valid_edits()}))
    assert not getattr(accepted, "is_error", False)
    assert "update calc.py" in str(accepted)

    bad = {"path": "calc.py", "action": "replace", "old_text": "x", "new_text": "y"}
    first = str(asyncio.run(registry.execute("apply_patch", bad)))
    second = str(asyncio.run(registry.execute("apply_patch", bad)))

    assert "last ACCEPTED" not in first, "the first rejection has no business showing a template"
    assert "last ACCEPTED" in second

    # the template is this session's accepted payload, shape for shape
    after_marker = second.split("long strings shortened:", 1)[1]
    payload_line = next(
        line for line in after_marker.splitlines() if line.strip().startswith("{")
    )
    template = json.loads(payload_line.strip())
    assert template["edits"][0]["path"] == "calc.py"
    assert template["edits"][0]["action"] == "replace"
    assert template["dry_run"] is False
    # the template is an EXAMPLE, never executable: it must not be mistakable for a call
    assert "[Analyze the error above" in second


def test_template_is_not_borrowed_from_another_session(tmp_path):
    """Two FileStates are two sessions. What one accepted is invisible to the other."""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")

    session_a = FileStates()
    session_b = FileStates()

    accepted = asyncio.run(
        _registry(tmp_path, session_a).execute("apply_patch", {"edits": _valid_edits()})
    )
    assert not getattr(accepted, "is_error", False)
    assert session_a.last_accepted_payload("apply_patch") is not None

    # session B never accepted anything, and rejecting twice must not reach into A
    registry_b = _registry(tmp_path, session_b)
    bad = {"path": "calc.py", "action": "replace", "old_text": "x", "new_text": "y"}
    for _ in range(2):
        text = str(asyncio.run(registry_b.execute("apply_patch", bad)))

    assert "last ACCEPTED" not in text
    assert session_b.last_accepted_payload("apply_patch") is None
    assert session_a.last_accepted_payload("apply_patch") is not None


def test_stale_anchor_names_real_lines_and_never_invents_one(tmp_path):
    """A stale old_text reports where its distinctive token really is, with line numbers."""
    (tmp_path / "calc.py").write_text(
        "import os\n"
        "WIDGET_LIMIT = 3\n"
        "\n"
        "def add(a, b):\n"
        "    w = WIDGET_LIMIT\n"
        "    return a + b\n"
    )
    tool = ApplyPatchTool(workspace=tmp_path, file_states=FileStates())

    result = asyncio.run(
        tool.execute(
            edits=[
                {
                    "path": "calc.py",
                    "action": "replace",
                    # the file has this token, but never in this arrangement
                    "old_text": "    w = WIDGET_LIMIT + 1",
                    "new_text": "    w = WIDGET_LIMIT - 1",
                }
            ]
        )
    )

    text = str(result)
    assert getattr(result, "is_error", False)
    assert "old_text not found in calc.py" in text
    assert "nearest line(s) containing 'WIDGET_LIMIT' in calc.py" in text
    # real line numbers, and the lines that actually carry the token
    assert "    2: WIDGET_LIMIT = 3" in text
    assert "    5: w = WIDGET_LIMIT" in text
    # never invent a line: nothing printed may lack the token
    printed = [ln for ln in text.splitlines() if ln.startswith("    ") and ": " in ln]
    assert printed, "the guidance should print at least one line"
    for line in printed:
        body = line.split(": ", 1)[1]
        assert "WIDGET_LIMIT" in body, f"printed a line that lacks the token: {line!r}"
    # and the write did not happen
    assert "w = WIDGET_LIMIT" in (tmp_path / "calc.py").read_text()


def test_a_common_keyword_does_not_beat_a_distinctive_token(tmp_path):
    """`return` matches nearly every line of a Python file; it must not be the token chosen."""
    (tmp_path / "calc.py").write_text(
        "def add(a, b):\n"
        "    total = a + b\n"
        "    return total\n"
    )
    tool = ApplyPatchTool(workspace=tmp_path, file_states=FileStates())

    result = asyncio.run(
        tool.execute(
            edits=[
                {
                    "path": "calc.py",
                    "action": "replace",
                    # both tokens exist in the file; `return` matches more lines than `total`
                    "old_text": "    return total_quantity",
                    "new_text": "    return 0",
                }
            ]
        )
    )

    text = str(result)
    assert "no line in calc.py contains 'total_quantity'" in text
    assert "nearest line(s) containing 'return'" not in text


def test_anchor_absent_from_the_file_says_so_plainly(tmp_path):
    """When the token is nowhere, the message says nowhere -- not the nearest thing."""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    tool = ApplyPatchTool(workspace=tmp_path, file_states=FileStates())

    result = asyncio.run(
        tool.execute(
            edits=[
                {
                    "path": "calc.py",
                    "action": "replace",
                    "old_text": "    return multiply(a, b)",
                    "new_text": "    return a - b",
                }
            ]
        )
    )

    text = str(result)
    assert "no line in calc.py contains 'multiply'" in text
    assert "nearest line(s)" not in text


def test_valid_patch_control(tmp_path):
    """CONTROL: a valid patch behaves exactly as before and carries none of the guidance."""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    registry = _registry(tmp_path)

    result = asyncio.run(registry.execute("apply_patch", {"edits": _valid_edits()}))

    text = str(result)
    assert not getattr(result, "is_error", False)
    assert text.startswith("Patch applied:")
    assert "update calc.py (+1/-1)" in text
    for absent in (
        "received keys",
        "`path` goes INSIDE",
        "last ACCEPTED",
        "nearest line(s)",
    ):
        assert absent not in text
    assert (tmp_path / "calc.py").read_text() == "def add(a, b):\n    return a - b\n"


def test_dry_run_does_not_become_a_template(tmp_path):
    """A dry run validated but applied nothing, so it is not an accepted payload."""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    states = FileStates()
    registry = _registry(tmp_path, states)

    result = asyncio.run(registry.execute("apply_patch", {"edits": _valid_edits(), "dry_run": True}))

    assert not getattr(result, "is_error", False)
    assert "dry-run succeeded" in str(result)
    assert states.last_accepted_payload("apply_patch") is None
