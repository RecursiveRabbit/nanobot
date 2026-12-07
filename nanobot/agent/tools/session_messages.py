"""Tools for sending bounded messages between persisted sessions."""

# pyright: reportIncompatibleMethodOverride=false

from __future__ import annotations

from nanobot.utils.strings import register_literal, text as string_text

_SESSION_MESSAGE_ENVELOPE = register_literal(
    "literal:session_message_envelope",
    "Message from @{source_name}.",
    group="Turns",
    advanced=True,
)
_SESSION_MESSAGE_REPLY_HINT = register_literal(
    "literal:session_message_reply_hint",
    " Reply with send_session_message.",
    group="Turns",
    advanced=True,
)

import asyncio
import json
import os
import time
from pathlib import Path
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, cast
from uuid import uuid4

from loguru import logger

from nanobot.agent.tools.base import Tool, ToolResult, tool_parameters
from nanobot.agent.tools.context import RequestContext, ToolContext, current_request_context
from nanobot.agent.tools.schema import (
    BooleanSchema,
    IntegerSchema,
    StringSchema,
    tool_parameters_schema,
)
from nanobot.bus.events import InboundMessage
from nanobot.config.paths import get_runtime_subdir
from nanobot.bus.origin import (
    ATTESTATION_HARNESS,
    ATTESTATION_RESIDENT_HANDLE,
    MessageOriginator,
)
from nanobot.bus.queue import MessageBus
from nanobot.runtime_context import RuntimeContextBlock
from nanobot.session.manager import SessionManager
from nanobot.session.session_handles import (
    SessionHandleResolver,
    normalize_session_handle,
    session_handle_for_name,
)
from nanobot.session.session_messages import (
    PERSISTED_ENVELOPE_KEY,
    SESSION_MESSAGE_METADATA_KEY,
    SessionMessageEnvelope,
    session_message_envelope,
)

_RATE_LIMIT_WINDOW_SECONDS = 60.0
MIN_REPLY_TIMEOUT_SECONDS = 5
MAX_REPLY_TIMEOUT_SECONDS = 60


# A receipt, not a better sentence (desk filing 2026-11-15).
#
# "Sent to @dova" was a claim about the call, not about arrival. A sender could not
# see pending as pending, and a queued message that arrives hours later lands in a
# context it was not written for — that already fired once: a fold prompt delivered
# nine hours late at 14:10. So a send writes down what it actually knows (the id,
# the target, the moment), and a status call answers from the TARGET'S OWN RECORD,
# which is the only artifact the sender cannot forge.
_RECEIPT_RETENTION_S = 86_400

# Test seam (#137). The suite used to write and PRUNE the live receipt file,
# because `_receipts_path()` resolves through the instance data dir and nothing
# in the test rig isolated it: one row moved the live file on every run, and a
# run under a mutated retention constant deleted ~70 real receipts inside their
# documented 24h life. `tests/conftest.py` points this at a throwaway file for
# the whole suite. It is a module attribute rather than an environment variable
# on purpose — a running process cannot set it by accident, which is the exact
# failure being guarded.
_RECEIPTS_PATH_OVERRIDE: Path | None = None


def _receipts_path() -> Path:
    if _RECEIPTS_PATH_OVERRIDE is not None:
        return _RECEIPTS_PATH_OVERRIDE
    return get_runtime_subdir("session-messages") / "receipts.json"


def _write_receipt(receipt: "SessionMessageReceipt", target_session_key: str, source_name: str) -> None:
    """Best-effort: a send must never fail because its receipt could not be filed."""
    try:
        path = _receipts_path()
        try:
            data = json.loads(path.read_text())
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        cutoff_ms = (time.time() - _RECEIPT_RETENTION_S) * 1000
        data = {
            k: v for k, v in data.items()
            if isinstance(v, dict) and float(v.get("queued_at_ms") or 0) >= cutoff_ms
        }
        data[receipt.message_id] = {
            "target": receipt.target_name,
            "target_session_key": target_session_key,
            "queued_at_ms": receipt.queued_at_ms,
            "source": source_name,
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        os.replace(tmp, path)
    except Exception:
        logger.warning("session message receipt not recorded for {}", receipt.message_id)


def _read_receipt(message_id: str) -> dict[str, Any] | None:
    try:
        data = json.loads(_receipts_path().read_text())
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    entry = data.get(message_id)
    return entry if isinstance(entry, dict) else None


@dataclass(frozen=True)
class SessionMessageReceipt:
    """What a send can prove at the moment it returns, and nothing more."""

    target_name: str
    message_id: str
    queued_at_ms: int


class SessionMessageError(ValueError):
    pass


class _CancelHandle(Protocol):
    def cancel(self) -> None: ...


@dataclass(slots=True)
class _PendingReply:
    timeout_seconds: int
    target_handle: str
    request: SessionMessageEnvelope
    timer: _CancelHandle | None = None


@tool_parameters(tool_parameters_schema())
class ListSessionsTool(Tool):
    """List the handles of other persisted sessions."""

    def __init__(self, sessions: SessionManager) -> None:
        self._handles = SessionHandleResolver(sessions)

    @classmethod
    def create(cls, ctx: ToolContext) -> Tool:
        if ctx.sessions is None:
            raise RuntimeError("list_sessions requires a session manager")
        return cls(ctx.sessions)

    @classmethod
    def enabled(cls, ctx: ToolContext) -> bool:
        return ctx.sessions is not None

    @property
    def name(self) -> str:
        return "list_sessions"

    @property
    def description(self) -> str:
        return "List other persisted sessions by @handle."

    async def execute(self, **kwargs: Any) -> str:
        request = current_request_context()
        if request is None or not request.session_key:
            return ToolResult.error("Error: session context is unavailable")
        handles = await asyncio.to_thread(self._handles.list_all)
        return json.dumps(
            [
                f"@{handle.name}"
                for handle in handles
                if handle.session_key != request.session_key
            ],
            ensure_ascii=True,
        )


@tool_parameters(
    tool_parameters_schema(
        to=StringSchema("Target @handle."),
        content=StringSchema("Message."),
        expect_reply=BooleanSchema(description="Notify this session if no reply arrives."),
        reply_timeout_seconds=IntegerSchema(
            description="Timeout before that notification; required when expect_reply is true.",
            minimum=MIN_REPLY_TIMEOUT_SECONDS,
            maximum=MAX_REPLY_TIMEOUT_SECONDS,
        ),
        required=["to", "content", "expect_reply"],
    )
)
class SendSessionMessageTool(Tool):
    """Send text to another persisted session."""

    def __init__(
        self,
        *,
        sessions: SessionManager,
        bus: MessageBus,
        max_messages_per_minute: int = 6,
        schedule_later: Callable[[float, Callable[[], None]], _CancelHandle] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._bus = bus
        self._handles = SessionHandleResolver(sessions)
        self._max_messages_per_minute = max_messages_per_minute
        self._schedule_later = schedule_later
        self._clock = clock or time.monotonic
        self._sent_at: OrderedDict[str, deque[float]] = OrderedDict()
        self._pending_replies: dict[tuple[str, str], _PendingReply] = {}
        self._expiry_tasks: set[asyncio.Task[None]] = set()
        self._send_lock = asyncio.Lock()

    @classmethod
    def create(cls, ctx: ToolContext) -> Tool:
        if ctx.sessions is None or ctx.bus is None:
            raise RuntimeError("send_session_message requires sessions and a message bus")
        return cls(
            sessions=ctx.sessions,
            bus=ctx.bus,
            max_messages_per_minute=ctx.config.max_session_messages_per_minute,
        )

    @classmethod
    def enabled(cls, ctx: ToolContext) -> bool:
        return ctx.sessions is not None and ctx.bus is not None

    @property
    def name(self) -> str:
        return "send_session_message"

    @property
    def description(self) -> str:
        return "Send a message to a persisted session by @handle."

    def runtime_context_provider(self):
        return self._provide_runtime_context

    async def _provide_runtime_context(
        self,
        request: RequestContext,
    ) -> RuntimeContextBlock | None:
        envelope = session_message_envelope(request.metadata)
        if envelope is None:
            return None
        source = session_handle_for_name(
            envelope["source_session_key"],
            envelope["source_handle"],
        )
        content = string_text(
            "literal:session_message_envelope", _SESSION_MESSAGE_ENVELOPE
        ).format(source_name=source.name)
        if envelope["expect_reply"]:
            content += string_text(
                "literal:session_message_reply_hint", _SESSION_MESSAGE_REPLY_HINT
            )
        return RuntimeContextBlock(source="session_message", content=content)

    async def execute(
        self,
        to: str,
        content: str,
        expect_reply: bool,
        reply_timeout_seconds: int | None = None,
        **kwargs: Any,
    ) -> str:
        from nanobot.utils.helpers import strip_think

        request = current_request_context()
        if request is None or not request.session_key:
            return ToolResult.error("Error: session context is unavailable")
        try:
            target = await self.enqueue(
                source_session_key=request.session_key,
                target_handle=to,
                content=strip_think(content),
                expect_reply=expect_reply,
                reply_timeout_seconds=reply_timeout_seconds,
            )
        except SessionMessageError as exc:
            return ToolResult.error(f"Error: {exc}")
        # Truthful at the only moment this call can know anything: the message is
        # queued. Arrival is a separate fact and has its own question.
        #
        # Custody is a THIRD fact, and it is bounded (#135). The inbound queue is
        # an in-process asyncio.Queue (bus/queue.py:35) and shutdown flushes
        # sessions, not the queue (cli/gateway_runtime.py: `await bus.drain()`
        # finishes pending event dispatches and never reads `inbound`), so a
        # restart before the recipient's next turn drops the message and this
        # receipt is all that is left of it — and the receipt is pruned at 24h.
        # "Queued" read as durable custody when it is RAM, so the bound is stated
        # on the surface that a sender actually reads.
        custody = (
            " It is held in gateway memory until the recipient's next turn — a gateway "
            "restart before then drops it, and this receipt is what is left of it "
            "(kept for 24 hours)."
        )
        if expect_reply:
            return (
                f"Queued for {target.target_name} — message {target.message_id}. It is in that "
                f"session's inbound queue; arrival has not been observed.{custody} A timeout notice "
                f"arrives after {reply_timeout_seconds}s if no reply comes."
            )
        return (
            f"Queued for {target.target_name} — message {target.message_id}. It is in that "
            f"session's inbound queue; arrival has not been observed.{custody}"
        )

    async def enqueue(
        self,
        *,
        source_session_key: str,
        target_handle: str,
        content: str,
        expect_reply: bool,
        reply_timeout_seconds: int | None = None,
    ) -> SessionMessageReceipt:
        timeout_seconds = self._validate_reply_timeout(expect_reply, reply_timeout_seconds)
        try:
            target_name = normalize_session_handle(target_handle)
        except ValueError as exc:
            raise SessionMessageError(str(exc)) from exc
        target = await asyncio.to_thread(self._handles.resolve, target_name)
        if target is None:
            raise SessionMessageError(f"session @{target_name} was not found")
        from nanobot.identity.activation import activation_store
        gate = activation_store()
        if gate.gate_enabled and not gate.is_active_for(
            target.session_key, "resident_messaging", handle=target.name
        ):
            # Inert sessions are addressable but not messageable (Evans
            # 2026-11-08): sending must never activate; refusal leaves the
            # session exactly as it was.
            raise SessionMessageError(
                f"session @{target.name} is not an activated agent; "
                "resident messaging unlocks only through deliberate onboarding"
            )

        source = await asyncio.to_thread(
            self._handles.handle_for_session,
            source_session_key,
        )
        if source is None:
            raise SessionMessageError("source session was not found")
        envelope: SessionMessageEnvelope = {
            "message_id": uuid4().hex,
            "created_at_ms": int(time.time() * 1000),
            "expect_reply": expect_reply,
            "source_handle": source.name,
            "source_session_key": source.session_key,
            "target_session_key": target.session_key,
        }
        reverse_wait_key = (target.session_key, source.session_key)
        wait_key = (source.session_key, target.session_key)

        async with self._send_lock:
            now = self._clock()
            cutoff = now - _RATE_LIMIT_WINDOW_SECONDS
            self._prune_expired_rate_limits(cutoff)
            sent_at = self._sent_at.get(source.session_key)
            if sent_at is None:
                sent_at = deque[float]()
            while sent_at and sent_at[0] <= cutoff:
                sent_at.popleft()
            if len(sent_at) >= self._max_messages_per_minute:
                raise SessionMessageError(
                    f"session message rate limit reached ({self._max_messages_per_minute}/minute)",
                )

            await self._bus.publish_inbound(InboundMessage(
                channel="system",
                sender_id="session",
                chat_id=target.session_key,
                content=content,
                metadata={SESSION_MESSAGE_METADATA_KEY: envelope},
                session_key_override=target.session_key,
                input_role="user",
                originator=MessageOriginator(
                    kind="resident",
                    label=source.name,
                    attestation=ATTESTATION_RESIDENT_HANDLE,
                    handle=source.name,
                    session_key=source.session_key,
                ),
            ))
            sent_at.append(now)
            self._sent_at[source.session_key] = sent_at
            self._sent_at.move_to_end(source.session_key)
            self._cancel_pending_reply(reverse_wait_key)
            if timeout_seconds is not None:
                self._cancel_pending_reply(wait_key)
                self._schedule_pending_reply(
                    wait_key,
                    timeout_seconds,
                    target.name,
                    envelope,
                )

        receipt = SessionMessageReceipt(
            target_name=target.name,
            message_id=cast(str, envelope["message_id"]),
            queued_at_ms=cast(int, envelope["created_at_ms"]),
        )
        _write_receipt(receipt, target.session_key, source.name)
        return receipt

    def _prune_expired_rate_limits(self, cutoff: float) -> None:
        """Drop sources ordered by their most recent successful send."""
        while self._sent_at:
            _, sent_at = next(iter(self._sent_at.items()))
            if sent_at[-1] > cutoff:
                return
            self._sent_at.popitem(last=False)

    @staticmethod
    def _validate_reply_timeout(
        expect_reply: bool,
        reply_timeout_seconds: int | None,
    ) -> int | None:
        if not expect_reply:
            return None
        if (
            reply_timeout_seconds is None
            or not MIN_REPLY_TIMEOUT_SECONDS
            <= reply_timeout_seconds
            <= MAX_REPLY_TIMEOUT_SECONDS
        ):
            raise SessionMessageError(
                "expect_reply=true requires reply_timeout_seconds between "
                f"{MIN_REPLY_TIMEOUT_SECONDS} and {MAX_REPLY_TIMEOUT_SECONDS}",
            )
        return reply_timeout_seconds

    def _cancel_pending_reply(self, key: tuple[str, str]) -> None:
        pending = self._pending_replies.pop(key, None)
        if pending is not None and pending.timer is not None:
            pending.timer.cancel()

    def _schedule_pending_reply(
        self,
        key: tuple[str, str],
        timeout_seconds: int,
        target_handle: str,
        request: SessionMessageEnvelope,
    ) -> None:
        pending = _PendingReply(
            timeout_seconds=timeout_seconds,
            target_handle=target_handle,
            request=request,
        )
        self._pending_replies[key] = pending

        def expire() -> None:
            task = asyncio.create_task(self._expire_pending_reply(key, pending))
            self._expiry_tasks.add(task)
            task.add_done_callback(self._on_expiry_task_done)

        schedule = self._schedule_later or asyncio.get_running_loop().call_later
        pending.timer = schedule(float(timeout_seconds), expire)

    def _on_expiry_task_done(self, task: asyncio.Task[None]) -> None:
        self._expiry_tasks.discard(task)
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            logger.exception("Session reply timeout delivery failed")

    async def _expire_pending_reply(
        self,
        key: tuple[str, str],
        expected: _PendingReply,
    ) -> None:
        async with self._send_lock:
            if self._pending_replies.get(key) is not expected:
                return
            self._pending_replies.pop(key, None)
            source_session_key = expected.request["source_session_key"]
            await self._bus.publish_inbound(InboundMessage(
                channel="system",
                sender_id="session_timeout",
                chat_id=source_session_key,
                content=(
                    f"No reply from @{expected.target_handle} after "
                    f"{expected.timeout_seconds} seconds."
                ),
                session_key_override=source_session_key,
                input_role="user",
                originator=MessageOriginator(
                    kind="system",
                    attestation=ATTESTATION_HARNESS,
                ),
            ))


@tool_parameters(
    tool_parameters_schema(
        message_id=StringSchema("The id returned when the message was queued."),
        required=["message_id"],
    )
)
class SessionMessageStatusTool(Tool):
    """Report whether a message sent with send_session_message has arrived.

    Answered from the TARGET's own record, which is the one artifact a sender
    cannot forge. "Queued" and "delivered" are different facts and this tool keeps
    them apart, with the age of the former.
    """

    def __init__(self, sessions: SessionManager) -> None:
        self._sessions = sessions

    @classmethod
    def create(cls, ctx: ToolContext) -> Tool:
        if ctx.sessions is None:
            raise RuntimeError("session_message_status requires a session manager")
        return cls(ctx.sessions)

    @classmethod
    def enabled(cls, ctx: ToolContext) -> bool:
        return ctx.sessions is not None

    @property
    def name(self) -> str:
        return "session_message_status"

    @property
    def description(self) -> str:
        return "Report whether a message sent with send_session_message has arrived."

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, message_id: str, **kwargs: Any) -> str:
        receipt = _read_receipt(message_id)
        if receipt is None:
            return (
                f"No receipt for message {message_id} in this instance: either it was never "
                f"queued here, or the receipt aged out after 24h."
            )
        target = receipt.get("target") or "?"
        key = receipt.get("target_session_key")
        queued_at_ms = receipt.get("queued_at_ms") or 0
        if isinstance(key, str) and key:
            try:
                # A read-only snapshot: a status check must never create or revive a
                # session as a side effect of asking about one message.
                session = await asyncio.to_thread(self._sessions.read_session_snapshot, key)
            except Exception:
                logger.warning("session message status could not read {}", key)
                session = None
            if session is not None:
                for message in session.messages:
                    # A delivered session message persists its envelope at the top level under
                    # `PERSISTED_ENVELOPE_KEY` (written by agent/loop.py); `metadata` is only the
                    # attribute name on a live request object. Read the persisted key first and
                    # keep the old one so any row that ever used it still resolves. Both sides now
                    # name the same constant, because #71 was each side spelling its own literal
                    # and the fixture agreeing with the reader.
                    envelope = session_message_envelope(
                        message.get(PERSISTED_ENVELOPE_KEY) or message.get("metadata")
                    )
                    if envelope is not None and envelope["message_id"] == message_id:
                        written = message.get("timestamp") or "an unrecorded moment"
                        return (
                            f"Delivered: message {message_id} is in @{target}'s record, "
                            f"written {written}."
                        )
        age_s = max(0, int(time.time() - float(queued_at_ms) / 1000.0))
        return (
            f"Pending: message {message_id} is not in @{target}'s record. Queued {age_s}s ago; "
            f"arrival has not been observed. It may still be queued, or it may have been dropped."
        )
