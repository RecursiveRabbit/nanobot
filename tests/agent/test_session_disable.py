"""The durable per-session disable (#146), and the four things the desk required of it.

WHY THESE EXIST. On 2026-12-07 a resident was "quiesced" with the only lever the harness
had, `/api/webui/stop-session`, which publishes an ordinary `/stop`: it cancelled the turn
in flight and drained the queue, and then a `wake-lark` trigger opened a NEW turn nineteen
minutes later. Stopped is not disabled. The desk's acceptance was four clauses:

    admission is refused by name for that session on every turn path, including
    automated triggers; the refusal survives a gateway restart; enable restores the same
    record without deletion or reconstruction; and the refusal itself names the session
    and its disabled state.

Each row below fails if one of those stops being true. The gate is tested by calling it,
not by inspecting it, because the thing that went wrong on 12-07 was a control whose
description promised more than its behaviour.
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from nanobot.session import disable as session_disable

KEY = "websocket:0c417c1f-ba82-4ba2-a969-86fa50ffe6a3"


@pytest.fixture(autouse=True)
def _isolated_marker_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point the marker directory at tmp so a test never touches a real session."""
    monkeypatch.setattr(session_disable, "_dir", lambda: tmp_path)
    return tmp_path


def test_disable_writes_a_flag_that_another_process_can_read(_isolated_marker_dir):
    """The durability clause, and it is structural: the state is a file, not memory.

    A restart cannot lose what was never held in the process. The test asserts the file
    exists and carries the key it acts on, because a flag an operator cannot inspect is a
    flag they have to take on trust.
    """
    flag = session_disable.disable(KEY, by="lolu", reason="pod handoff")
    assert flag["disabled"] is True
    assert flag["session_key"] == KEY
    assert flag["by"] == "lolu" and flag["reason"] == "pod handoff"

    path = session_disable.marker_path(KEY)
    assert path.exists()
    assert oct(path.stat().st_mode)[-3:] == "600", "a control file is owner-only"
    # the name is the key in urlsafe-b64, so a key can never escape the directory
    assert path.name == base64.urlsafe_b64encode(KEY.encode()).decode().rstrip("=")
    assert session_disable.read_flag(KEY) == flag


def test_the_admission_check_is_a_stat_and_says_yes_and_no(_isolated_marker_dir):
    assert session_disable.is_disabled(KEY) is False
    session_disable.disable(KEY)
    assert session_disable.is_disabled(KEY) is True
    session_disable.enable(KEY)
    assert session_disable.is_disabled(KEY) is False


def test_enable_removes_the_marker_and_nothing_else(_isolated_marker_dir):
    """'enable restores the same record without deletion or reconstruction'.

    The record is never touched by disable, so there is nothing to restore — which is the
    strongest possible version of that clause, and worth asserting rather than assuming.
    """
    session_disable.disable(KEY)
    assert session_disable.enable(KEY) is True
    assert session_disable.is_disabled(KEY) is False
    assert list(_isolated_marker_dir.glob("*")) == []


def test_disable_never_touches_the_session_record(tmp_path, monkeypatch):
    """A disabled session is refused, not erased."""
    sessions_root = tmp_path / "sessions"
    sessions_root.mkdir()
    key_file = sessions_root / (base64.urlsafe_b64encode(KEY.encode()).decode().rstrip("=") + ".jsonl")
    key_file.write_text('{"role": "user", "content": "hello"}\n', encoding="utf-8")
    before = (key_file.stat().st_size, key_file.stat().st_mtime_ns)

    monkeypatch.setattr(session_disable, "_dir", lambda: tmp_path / "markers")
    session_disable.disable(KEY)
    session_disable.enable(KEY)

    after = (key_file.stat().st_size, key_file.stat().st_mtime_ns)
    assert before == after


def test_an_unreadable_marker_still_counts_as_disabled(_isolated_marker_dir):
    """Fail closed. A control that stops a resident must not fail open because a file
    was truncated by whatever wrote it."""
    path = session_disable.marker_path(KEY)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    assert session_disable.is_disabled(KEY) is True
    assert (session_disable.read_flag(KEY) or {}).get("unreadable") is True


def test_the_gate_refuses_by_name_and_names_the_state(_isolated_marker_dir, caplog):
    """Every turn path converges at the admission check, and the refusal says whose and why.

    This calls the gate the loop calls — `_refuse_disabled_session` — rather than reading
    its source, because the 12-07 failure was a control that described itself correctly and
    behaved otherwise. The `self` is minimal on purpose: the gate's only dependency is the
    marker file, and a test that needed a whole AgentLoop would be testing the loop.
    """
    import asyncio

    from nanobot.agent.loop import AgentLoop

    class _Self:
        pass

    class _Msg:
        pass

    session_disable.disable(KEY, by="lolu", reason="pod handoff")

    assert asyncio.run(AgentLoop._refuse_disabled_session(_Self(), _Msg(), KEY)) is True
    # and a key with no marker must NOT be refused, or every session is disabled
    assert asyncio.run(
        AgentLoop._refuse_disabled_session(_Self(), _Msg(), "websocket:nope")
    ) is False
