"""#136 — a session message delivered while the recipient is MID-TURN.

`_to_user_message` (inside `_drain_pending` in `_run_agent_loop`) builds the user
row that `_save_turn` later persists. It stamped the speaker and the text but
neither the session-message envelope nor the runtime-context OWNER, so the row
that reached the record was indistinguishable — to `session_message_status` —
from a message that had never arrived. That is #71's cost on the path a sender
meets most often in this house: the recipient being busy.

Measured upstream (lolu, 2026-12-07) on nime's own row: keys
`['_runtime_context', 'content', 'originator', 'role', 'timestamp']` — no
`message_metadata`, no `_runtime_context.owner` — while the idle-path row for
the same sender an hour earlier carried both.

This test drives the REAL injection path with a REAL pending queue and then runs
the REAL persistence step, so what it asserts on is the row that reaches the
file, not the row that reaches the model.
"""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from nanobot.agent.context import TranscriptInput
from nanobot.agent.loop import AgentLoop, TurnContext, TurnKind
from nanobot.agent.tools.context import RequestContext
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.providers.base import LLMResponse
from nanobot.session.manager import SessionManager
from nanobot.session.session_messages import (
    PERSISTED_ENVELOPE_KEY,
    SESSION_MESSAGE_METADATA_KEY,
    session_message_envelope,
)

MESSAGE_ID = "5205faf4340a4bd39830ca7ec82207ab"


def _make_loop(workspace: Path) -> AgentLoop:
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.chat_stream_with_retry = AsyncMock(return_value=LLMResponse(content="ok"))
    loop = AgentLoop(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        model="test-model",
    )
    loop.tools.get_definitions = MagicMock(return_value=[])
    return loop


def _turn_context(loop: AgentLoop, msg: InboundMessage) -> TurnContext:
    return TurnContext(
        msg=msg,
        session_key=f"{msg.channel}:{msg.chat_id}",
        turn_id="turn-1",
        runtime=loop.llm_runtime(),
        kind=TurnKind.USER,
        delivery=loop.turn_delivery_factory.create(msg, f"{msg.channel}:{msg.chat_id}"),
    )


def _delivered_envelope() -> dict[str, object]:
    return {
        "_session_message": {
            "message_id": MESSAGE_ID,
            "created_at_ms": 1796653391440,
            "expect_reply": False,
            "source_handle": "lolu",
            "source_session_key": "websocket:64978e85-0ca1-4a63-9923-e6786087cbdd",
            "target_session_key": "cli:c",
        }
    }


@pytest.mark.asyncio
async def test_a_midturn_message_persists_the_envelope_the_status_tool_reads(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    loop = _make_loop(workspace)

    pending_queue: asyncio.Queue[InboundMessage] = asyncio.Queue()
    await pending_queue.put(
        InboundMessage(
            channel="cli",
            sender_id="lolu",
            chat_id="c",
            content="bomu answered the image-set flag in full.",
            metadata=_delivered_envelope(),
        )
    )

    runtime = loop.llm_runtime()
    result = await loop._run_agent_loop(
        TranscriptInput(
            history=[{"role": "user", "content": "hello"}],
            current_message=None,
        ),
        runtime=runtime,
        request_context=RequestContext(
            channel="cli", chat_id="c", session_key="cli:c", runtime=runtime
        ),
        pending_queue=pending_queue,
    )
    assert result.had_injections is True

    injected = [
        message
        for message in result.messages
        if message.get("role") == "user" and "image-set flag" in str(message.get("content"))
    ]
    assert len(injected) == 1, "the mid-turn injection should contribute exactly one user row"
    row = injected[0]

    # 1. the envelope the status tool looks for, at the top level, under the shared key
    assert PERSISTED_ENVELOPE_KEY in row
    envelope = session_message_envelope(row[PERSISTED_ENVELOPE_KEY])
    assert envelope is not None
    assert envelope["message_id"] == MESSAGE_ID

    # 2. the owner, so a reader can attribute the runtime-context block. Before
    #    persistence it is still the internal `_meta["runtime_context"]`; the
    #    top-level `_runtime_context` key is produced by `_save_turn` (asserted
    #    below), which is precisely the mapping that could lose it.
    owner = row["_meta"]["runtime_context"]["owner"]
    assert owner["session"] == "cli:c"
    assert "handle" in owner

    # 3. and it survives the persistence step unchanged. `_save_turn` copies the
    #    row with `dict(message)` and maps `_meta["runtime_context"]` onto the
    #    top-level `_runtime_context` key, so this asserts what lands in the file.
    sessions = SessionManager(tmp_path / "sessions")
    session = sessions.get_or_create("cli:c")
    loop._save_turn(session, result.messages, 0)

    persisted = [
        message
        for message in session.messages
        if message.get("role") == "user" and "image-set flag" in str(message.get("content"))
    ]
    assert len(persisted) == 1
    saved = persisted[0]
    assert session_message_envelope(saved.get(PERSISTED_ENVELOPE_KEY))["message_id"] == MESSAGE_ID
    assert saved["_runtime_context"]["owner"]["session"] == "cli:c"


@pytest.mark.asyncio
async def test_a_midturn_message_without_a_session_envelope_is_left_alone(
    tmp_path: Path,
) -> None:
    """The control: an ordinary pending user input gains no envelope it never had.

    Without this row, "always write message_metadata" would pass the test above
    and would be wrong — most mid-turn injections are not session messages.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    loop = _make_loop(workspace)

    pending_queue: asyncio.Queue[InboundMessage] = asyncio.Queue()
    await pending_queue.put(
        InboundMessage(
            channel="cli",
            sender_id="u",
            chat_id="c",
            content="an ordinary follow-up",
        )
    )

    runtime = loop.llm_runtime()
    result = await loop._run_agent_loop(
        TranscriptInput(
            history=[{"role": "user", "content": "hello"}],
            current_message=None,
        ),
        runtime=runtime,
        request_context=RequestContext(
            channel="cli", chat_id="c", session_key="cli:c", runtime=runtime
        ),
        pending_queue=pending_queue,
    )

    row = [
        message
        for message in result.messages
        if message.get("role") == "user" and "ordinary follow-up" in str(message.get("content"))
    ][0]
    assert PERSISTED_ENVELOPE_KEY not in row
    assert session_message_envelope(row.get(PERSISTED_ENVELOPE_KEY)) is None
