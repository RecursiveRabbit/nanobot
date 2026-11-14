"""Tests for the context-exceeded strip (Evans 2026-10-10): shears, not a
summary.

No cap on strips (Evans 2026-11-12, reissued 2026-11-14): every pressure
trip strips, as often as the turn needs. The only guard is stale-not-recent
— the most recent tool results are the turn's working set and are kept — and
the only brake is running out of stale tool output to shear."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nanobot.agent.context_governance import (
    CONTEXT_STRIP_METADATA_KEY,
    CONTEXT_STRIP_PLACEHOLDER,
    reset_strip_ledger,
)
from nanobot.agent.loop import AgentLoop
from nanobot.session.manager import Session


def _make_loop(tmp_path):
    from nanobot.bus.queue import MessageBus

    bus = MessageBus()
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"

    with patch("nanobot.agent.loop.ContextBuilder"), \
         patch("nanobot.agent.loop.SessionManager") as mock_sessions, \
         patch("nanobot.agent.loop.SubagentManager") as mock_sub_mgr:
        mock_sub_mgr.return_value.cancel_by_session = AsyncMock(return_value=0)
        loop = AgentLoop(bus=bus, provider=provider, workspace=tmp_path)

    loop.sessions = mock_sessions.return_value
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(exist_ok=True)

    def _session_path(key: str):
        return sessions_dir / f"{key.replace(':', '_')}.jsonl"

    loop.sessions._get_session_path = _session_path
    loop.consolidator = MagicMock()
    loop.consolidator.get_lock = lambda key: asyncio.Lock()
    return loop


def _persist(session: Session, loop) -> None:
    """Write the session file the way the turn pipeline would have."""
    import json

    path = loop.sessions._get_session_path(session.key)
    path.write_text(
        "\n".join(json.dumps(message) for message in session.messages) + "\n",
        encoding="utf-8",
    )


def _session_with_tool_results() -> Session:
    return Session(
        key="websocket:test",
        messages=[
            {"role": "user", "content": "read those files"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }],
            },
            {
                "role": "tool",
                "tool_call_id": "call-1",
                "name": "read_file",
                "content": "a very large file body",
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call-2",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }],
            },
            {
                "role": "tool",
                "tool_call_id": "call-2",
                "name": "read_file",
                "content": "another large file body",
            },
            {"role": "assistant", "content": "here is what I found"},
        ],
        provider_state=None,
    )


async def test_strip_replaces_every_stale_tool_result_durably(tmp_path):
    loop = _make_loop(tmp_path)
    session = _session_with_tool_results()
    session.provider_state = MagicMock()  # stands in for a ProviderConversationState
    _persist(session, loop)
    session_path = loop.sessions._get_session_path(session.key)
    original_bytes = session_path.read_bytes()

    outcome = await loop._context_strip_for_turn(
        session, workspace=tmp_path, keep_recent_tool_results=0,
    )

    assert outcome.status == "stripped"
    # The desk's boundary: BEFORE any mutation, a verified full-fidelity
    # sibling exists beside the session file, discoverable by ingress.
    siblings = list(session_path.parent.glob(f"{session_path.name}.pre-strip-*.bak"))
    assert len(siblings) == 1
    assert siblings[0].read_bytes() == original_bytes
    meta_preservation = session.metadata[CONTEXT_STRIP_METADATA_KEY][
        "last_preservation"
    ]
    assert meta_preservation == siblings[0].name
    tool_messages = [m for m in session.messages if m.get("role") == "tool"]
    assert [m["content"] for m in tool_messages] == [
        CONTEXT_STRIP_PLACEHOLDER,
        CONTEXT_STRIP_PLACEHOLDER,
    ]
    # Everything else byte-identical.
    assert session.messages[0]["content"] == "read those files"
    assert session.messages[5]["content"] == "here is what I found"
    # Fresh provider request required after rewriting history.
    assert session.provider_state is None
    # The ledger lives in session metadata — one door.
    meta = session.metadata[CONTEXT_STRIP_METADATA_KEY]
    assert meta["count"] == 1
    assert meta["consent_pending"] is False
    assert meta["last_at"]
    loop.sessions.save.assert_called_with(session)
    # The returned history carries the placeholder, not the fat content.
    assert any(
        m.get("content") == CONTEXT_STRIP_PLACEHOLDER for m in outcome.history
    )
    assert all(
        "large file body" not in str(m.get("content")) for m in outcome.history
    )


async def test_strip_is_idempotent_on_placeholders(tmp_path):
    loop = _make_loop(tmp_path)
    session = Session(
        key="websocket:test",
        messages=[{
            "role": "tool",
            "tool_call_id": "call-1",
            "name": "read_file",
            "content": CONTEXT_STRIP_PLACEHOLDER,
        }],
    )

    outcome = await loop._context_strip_for_turn(session, workspace=tmp_path)

    # Nothing unstripped remains: the handler refuses rather than burning
    # the session's one automatic strip on a no-op.
    assert outcome.status == "consent_required"
    assert outcome.reason == "strip-exhausted"
    assert CONTEXT_STRIP_METADATA_KEY not in session.metadata


async def _append_turn(session: Session, index: int) -> None:
    """Add one assistant/tool pair, the way a later turn would."""
    session.messages.extend([
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": f"call-{index}",
                "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }],
        },
        {
            "role": "tool",
            "tool_call_id": f"call-{index}",
            "name": "read_file",
            "content": f"body number {index}",
        },
    ])


async def test_strip_has_no_cap_across_trips(tmp_path):
    """Evans 2026-11-12, reissued 2026-11-14: no limit on strips.

    Three pressure trips on one session, three shears, three siblings. The
    old law would have paused on the second.
    """
    loop = _make_loop(tmp_path)
    session = _session_with_tool_results()
    _persist(session, loop)
    session_path = loop.sessions._get_session_path(session.key)

    statuses = []
    for trip in range(3):
        if trip:
            await _append_turn(session, trip)
        outcome = await loop._context_strip_for_turn(
            session, workspace=tmp_path, keep_recent_tool_results=0,
        )
        statuses.append(outcome.status)

    assert statuses == ["stripped", "stripped", "stripped"]
    meta = session.metadata[CONTEXT_STRIP_METADATA_KEY]
    assert meta["count"] == 3
    assert meta["consent_pending"] is False
    # Every strip keeps its own record — no shear without a twin.
    siblings = list(session_path.parent.glob(f"{session_path.name}.pre-strip-*.bak"))
    assert len(siblings) == 3


async def test_strip_ignores_a_ledger_that_already_has_a_count(tmp_path):
    """The count is visibility now, not a gate."""
    loop = _make_loop(tmp_path)
    session = _session_with_tool_results()
    session.metadata[CONTEXT_STRIP_METADATA_KEY] = {
        "count": 7,
        "consent_grants": 0,
        "consent_pending": True,
    }
    _persist(session, loop)

    outcome = await loop._context_strip_for_turn(
        session, workspace=tmp_path, keep_recent_tool_results=0,
    )

    assert outcome.status == "stripped"
    meta = session.metadata[CONTEXT_STRIP_METADATA_KEY]
    assert meta["count"] == 8
    assert meta["consent_pending"] is False


async def test_strip_keeps_the_working_set(tmp_path):
    """Stale, not recent: the last N tool results are never sheared."""
    loop = _make_loop(tmp_path)
    session = Session(
        key="websocket:test",
        messages=[{"role": "user", "content": "walk the repo"}],
    )
    for index in range(12):
        await _append_turn(session, index)
    _persist(session, loop)

    outcome = await loop._context_strip_for_turn(session, workspace=tmp_path)

    assert outcome.status == "stripped"
    assert outcome.stripped == 4
    assert outcome.kept_recent == 8
    contents = [m["content"] for m in session.messages if m.get("role") == "tool"]
    assert contents[:4] == [CONTEXT_STRIP_PLACEHOLDER] * 4
    assert contents[4:] == [f"body number {index}" for index in range(4, 12)]


async def test_strip_with_only_in_flight_results_is_exhausted(tmp_path):
    """A working set alone is not an overflow the shears can answer."""
    loop = _make_loop(tmp_path)
    session = _session_with_tool_results()
    _persist(session, loop)

    outcome = await loop._context_strip_for_turn(session, workspace=tmp_path)

    assert outcome.status == "consent_required"
    assert outcome.reason == "strip-exhausted"
    assert "belongs to this turn" in (outcome.user_notice or "")


async def test_strip_exhausted_writes_errors_door_record(tmp_path):
    loop = _make_loop(tmp_path)
    session = Session(
        key="websocket:test",
        messages=[{"role": "user", "content": "a very long prose turn"}],
    )

    outcome = await loop._context_strip_for_turn(session, workspace=tmp_path)

    assert outcome.status == "consent_required"
    assert outcome.reason == "strip-exhausted"
    assert outcome.error_file is not None
    record = tmp_path / "errors" / outcome.error_file.removeprefix("./errors/")
    assert "no shearable tool results" in record.read_text()


async def test_strip_without_workspace_still_strips(tmp_path):
    loop = _make_loop(tmp_path)
    session = _session_with_tool_results()
    _persist(session, loop)

    outcome = await loop._context_strip_for_turn(
        session, workspace=None, keep_recent_tool_results=0,
    )

    assert outcome.status == "stripped"
    assert outcome.error_file is None


async def test_strip_refused_when_preservation_fails(tmp_path, monkeypatch):
    """No sibling, no strip: the record is never rewritten without its twin."""
    loop = _make_loop(tmp_path)
    session = _session_with_tool_results()
    _persist(session, loop)
    monkeypatch.setattr(
        "nanobot.agent.loop.write_preservation_sibling",
        lambda *args, **kwargs: None,
    )

    outcome = await loop._context_strip_for_turn(
        session, workspace=tmp_path, keep_recent_tool_results=0,
    )

    assert outcome.status == "refused"
    assert outcome.reason == "preservation-unavailable"
    assert any(
        "large file body" in str(m.get("content")) for m in session.messages
    )
    assert CONTEXT_STRIP_METADATA_KEY not in session.metadata
    assert outcome.error_file is not None
    record = tmp_path / "errors" / outcome.error_file.removeprefix("./errors/")
    assert record.exists()


async def test_strip_command_runs_the_shear_now(tmp_path):
    """Evans 2026-11-10: /strip runs the shear immediately. Evans 2026-11-14:
    there is no strip budget to record either — the sibling is still
    required and the ledger still counts, but a command no longer buys
    consent, because nothing gates on it."""
    from nanobot.command.builtin import cmd_strip

    loop = _make_loop(tmp_path)
    session = _session_with_tool_results()
    _persist(session, loop)
    ctx = MagicMock()
    ctx.loop = loop
    ctx.session = session
    ctx.key = session.key
    ctx.msg.channel = "websocket"
    ctx.msg.chat_id = "test"
    ctx.msg.metadata = {}

    reply = await cmd_strip(ctx)

    assert "Context strip complete" in reply.content
    assert "2 tool result(s) stripped" in reply.content
    tools = [m for m in session.messages if m.get("role") == "tool"]
    assert tools and all(m["content"] == CONTEXT_STRIP_PLACEHOLDER for m in tools)
    meta = session.metadata[CONTEXT_STRIP_METADATA_KEY]
    assert meta["count"] == 1
    assert meta["consent_pending"] is False
    assert "consent_grants" not in meta
    assert reply.metadata.get("render_as") == "text"


async def test_strip_command_reports_exhausted(tmp_path):
    """Prose-only sessions: the command answers with the way through
    (/compact, /new), never a fake success."""
    from nanobot.command.builtin import cmd_strip

    loop = _make_loop(tmp_path)
    session = Session(
        key="websocket:test",
        messages=[{"role": "user", "content": "a very long prose turn"}],
    )
    _persist(session, loop)
    ctx = MagicMock()
    ctx.loop = loop
    ctx.session = session
    ctx.key = session.key
    ctx.msg.channel = "websocket"
    ctx.msg.chat_id = "test"
    ctx.msg.metadata = {}

    reply = await cmd_strip(ctx)

    assert "Context strip complete" not in reply.content
    assert "/compact" in reply.content


async def test_strip_again_command_runs_another_strip(tmp_path):
    """The grant verb folded into what it always meant: strip again."""
    from nanobot.command.builtin import cmd_strip_again

    loop = _make_loop(tmp_path)
    session = _session_with_tool_results()
    session.metadata[CONTEXT_STRIP_METADATA_KEY] = {
        "count": 1,
        "consent_grants": 0,
        "consent_pending": True,
    }
    _persist(session, loop)
    ctx = MagicMock()
    ctx.loop = loop
    ctx.session = session
    ctx.key = session.key
    ctx.msg.channel = "websocket"
    ctx.msg.chat_id = "test"
    ctx.msg.metadata = {}

    reply = await cmd_strip_again(ctx)

    meta = session.metadata[CONTEXT_STRIP_METADATA_KEY]
    assert meta["count"] == 2
    assert meta["consent_pending"] is False
    assert "Context strip complete" in reply.content
    tools = [m for m in session.messages if m.get("role") == "tool"]
    assert all(m["content"] == CONTEXT_STRIP_PLACEHOLDER for m in tools)


async def test_strip_exhausted_gate_carries_user_notice(tmp_path):
    """The pause gate speaks when the shears run out of stale output: the
    reason and the release valve, delivered in-channel — never an opaque
    failure."""
    loop = _make_loop(tmp_path)
    session = _session_with_tool_results()
    _persist(session, loop)

    outcome = await loop._context_strip_for_turn(session, workspace=tmp_path)

    assert outcome.status == "consent_required"
    assert outcome.reason == "strip-exhausted"
    assert outcome.user_notice is not None
    assert "/compact" in outcome.user_notice
    assert "/new" in outcome.user_notice
    assert "pause gate" in outcome.user_notice.lower()
    assert "working set" in outcome.user_notice
    # And it points at the durable record.
    assert outcome.error_file is not None
    assert outcome.error_file in outcome.user_notice


async def test_strip_exhausted_carries_user_notice(tmp_path):
    """Nothing left to strip is a different gate: the notice names /compact
    and /new, not /strip-again — the shears cannot help with prose."""
    loop = _make_loop(tmp_path)
    session = Session(
        key="websocket:test",
        messages=[{"role": "user", "content": "a very long prose turn"}],
    )

    outcome = await loop._context_strip_for_turn(session, workspace=tmp_path)

    assert outcome.status == "consent_required"
    assert outcome.reason == "strip-exhausted"
    assert outcome.user_notice is not None
    assert "/compact" in outcome.user_notice
    assert "/strip-again" not in outcome.user_notice


async def test_strip_preservation_refusal_carries_user_notice(tmp_path, monkeypatch):
    """No sibling, no strip — and the user hears that it is a storage
    problem, not a context one."""
    loop = _make_loop(tmp_path)
    session = _session_with_tool_results()
    _persist(session, loop)
    monkeypatch.setattr(
        "nanobot.agent.loop.write_preservation_sibling",
        lambda *args, **kwargs: None,
    )

    outcome = await loop._context_strip_for_turn(
        session, workspace=tmp_path, keep_recent_tool_results=0,
    )

    assert outcome.status == "refused"
    assert outcome.user_notice is not None
    assert "storage problem" in outcome.user_notice
    assert "untouched" in outcome.user_notice


class TestStripLedgerResetOnFold:
    """Evans 2026-11-07: one strip per session EPISODE — a successful fold
    closes the episode and resets the ledger (twice in one day, not twice
    ever)."""

    def test_reset_drains_episode_into_lifetime(self):
        metadata = {
            CONTEXT_STRIP_METADATA_KEY: {
                "count": 2,
                "consent_grants": 1,
                "consent_pending": True,
                "last_at": "2026-11-06T17:34:00",
                "last_preservation": "session.jsonl.pre-strip-20261106.bak",
            }
        }

        assert reset_strip_ledger(metadata, reason="goodnight-fold") is True

        meta = metadata[CONTEXT_STRIP_METADATA_KEY]
        assert meta["count"] == 0
        assert meta["consent_grants"] == 0
        assert meta["consent_pending"] is False
        # The audit door keeps both clocks: the episode reset AND the
        # lifetime tally, with the preservation reference untouched.
        assert meta["lifetime_strips"] == 2
        assert meta["last_at"] == "2026-11-06T17:34:00"
        assert meta["last_preservation"] == "session.jsonl.pre-strip-20261106.bak"
        assert meta["last_reset_reason"] == "goodnight-fold"
        assert meta["last_reset_at"]

    def test_lifetime_accumulates_across_episodes(self):
        metadata = {
            CONTEXT_STRIP_METADATA_KEY: {"count": 1, "lifetime_strips": 3}
        }
        assert reset_strip_ledger(metadata, reason="compact-fold") is True
        assert metadata[CONTEXT_STRIP_METADATA_KEY]["lifetime_strips"] == 4

    def test_absent_ledger_is_untouched(self):
        metadata: dict = {}
        assert reset_strip_ledger(metadata, reason="goodnight-fold") is False
        assert CONTEXT_STRIP_METADATA_KEY not in metadata

    def test_clean_ledger_is_untouched(self):
        """No scar, no entry: a ledger already at zero is not rewritten."""
        metadata = {
            CONTEXT_STRIP_METADATA_KEY: {
                "count": 0,
                "consent_grants": 0,
                "consent_pending": False,
            }
        }
        assert reset_strip_ledger(metadata, reason="goodnight-fold") is False
        assert "last_reset_at" not in metadata[CONTEXT_STRIP_METADATA_KEY]


async def test_strip_ages_out_reasoning_before_the_current_turn(tmp_path):
    """Evans 2026-12-14: reasoning text kept in the transcript was 23-35% of a
    full window on 2026-12-14. The strip blanks reasoning_content on assistants
    BEFORE the last user message — the turn in flight keeps its own chain (the
    provider backfills "" for anything missing it)."""
    loop = _make_loop(tmp_path)
    session = Session(
        key="websocket:test",
        messages=[
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "", "reasoning_content": "old thinking",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": "body"},
            {"role": "assistant", "content": "done", "reasoning_content": "still old"},
            {"role": "user", "content": "second"},
            {"role": "assistant", "content": "", "reasoning_content": "current chain",
             "tool_calls": [{"id": "c2", "type": "function",
                             "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c2", "name": "read_file", "content": "body2"},
        ],
        provider_state=None,
    )
    _persist(session, loop)

    outcome = await loop._context_strip_for_turn(
        session, workspace=tmp_path, keep_recent_tool_results=0,
    )

    assert outcome.status == "stripped"
    assert session.messages[1]["reasoning_content"] == ""
    assert session.messages[3]["reasoning_content"] == ""
    assert session.messages[5]["reasoning_content"] == "current chain"
    assert "reasoning block(s) aged out" in (outcome.reason or "")


async def test_idle_sweep_strip_takes_the_whole_stale_set(tmp_path):
    """Idle > 1h (Evans 2026-11-14): nothing is in flight, so the sweep

    takes every tool result — not just the ones older than the last N — and
    still pays the preservation price before it edits the record.
    """
    loop = _make_loop(tmp_path)
    session = _session_with_tool_results()
    _persist(session, loop)

    outcome = await loop._strip_idle_session_for_sweep(session)

    assert outcome.status == "stripped"
    assert outcome.stripped == 2
    assert outcome.kept_recent == 0
    tools = [m for m in session.messages if m.get("role") == "tool"]
    assert [m["content"] for m in tools] == [CONTEXT_STRIP_PLACEHOLDER] * 2
    session_path = loop.sessions._get_session_path(session.key)
    siblings = list(session_path.parent.glob(f"{session_path.name}.pre-strip-*.bak"))
    assert len(siblings) == 1
