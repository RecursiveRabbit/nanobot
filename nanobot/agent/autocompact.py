"""Auto compact: proactive compression of idle sessions to reduce token cost and latency."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Coroutine

from loguru import logger

from nanobot.events import NO_EVENTS, EventSink
from nanobot.session.manager import Session, SessionManager
from nanobot.session.summary import (
    SessionSummary,
    is_retired_summary_checkpoint,
    session_summary_from_metadata,
)

if TYPE_CHECKING:
    from nanobot.agent.memory import Consolidator
    from nanobot.utils.llm_runtime import LLMRuntime

SessionEventFactory = Callable[[str], EventSink]


def _strip_placeholder() -> str:
    """The frozen strip line, imported lazily to keep the module graph flat."""
    from nanobot.agent.context_governance import CONTEXT_STRIP_PLACEHOLDER

    return CONTEXT_STRIP_PLACEHOLDER


class AutoCompact:
    def __init__(self, sessions: SessionManager, consolidator: Consolidator,
                 session_ttl_minutes: int = 0,
                 bind_events: SessionEventFactory | None = None,
                 idle_strip_after_minutes: int = 0,
                 strip_idle: Callable[[Session], Awaitable[Any]] | None = None):
        self.sessions = sessions
        self.consolidator = consolidator
        self._ttl = session_ttl_minutes
        self._archiving: set[str] = set()
        self._summaries: dict[str, SessionSummary] = {}
        self._bind_events = bind_events
        # Idle strip (Evans 2026-11-14): old tool results are stale and cost
        # usage on every later request, so a session that has been quiet for
        # an hour has its tool output sheared with no model call. Nothing is
        # in flight, so this needs no consent and no working-set guard —
        # which is exactly why it can be unconditional across the fleet.
        self._idle_strip_minutes = idle_strip_after_minutes
        self._strip_idle = strip_idle
        self._stripping: set[str] = set()

    def _is_expired(self, ts: datetime | str | None,
                    now: datetime | None = None) -> bool:
        return self._is_idle_at_least(ts, self._ttl, now)

    def _is_idle_at_least(self, ts: datetime | str | None, minutes: int,
                          now: datetime | None = None) -> bool:
        if minutes <= 0 or not ts:
            return False
        try:
            if isinstance(ts, str):
                ts = datetime.fromisoformat(ts)
            current = now or datetime.now()
            if getattr(ts, "tzinfo", None) is not None or current.tzinfo is not None:
                idle_seconds = current.timestamp() - ts.timestamp()
            else:
                idle_seconds = (current - ts).total_seconds()
        except (OSError, OverflowError, TypeError, ValueError):
            # list_sessions() forwards raw persisted metadata; an unusable value
            # must not escape the idle scan and stop the agent loop.
            return False
        return idle_seconds >= minutes * 60

    def _has_unarchived_messages(self, key: str) -> bool:
        session = self.sessions.get_or_create(key)
        return any(
            not message.get("_command") and not is_retired_summary_checkpoint(message)
            for message in session.messages[session.last_archived:]
        )

    def _has_unstripped_tool_results(self, key: str) -> bool:
        """Whether an idle strip would actually shear something.

        This is the cheap pre-check that keeps the sweep quiet: after a
        strip every tool result is already a placeholder, so the next idle
        hour must not re-enter the handler (which would take the lock and
        write an exhausted record for having been asked twice).
        """
        placeholder = _strip_placeholder()
        session = self.sessions.get_or_create(key)
        return any(
            message.get("role") == "tool"
            and message.get("content") != placeholder
            for message in session.messages
        )

    def check_expired(
        self,
        schedule_background: Callable[[Coroutine[Any, Any, None]], None],
        resolve_runtime: Callable[[Session], LLMRuntime],
        active_session_keys: Collection[str] = (),
    ) -> None:
        """Schedule archival for idle sessions, skipping those with in-flight agent tasks.

        The idle strip runs first (Evans 2026-11-14): a session quiet for
        ``idle_strip_after_minutes`` has its stale tool results sheared with
        no model call, before any fold considers summarizing it. A session
        is handed to the strip only when a strip would change it, so a
        quiet session costs one scan and nothing else.
        """
        now = datetime.now()
        for info in self.sessions.list_sessions():
            key = info.get("key", "")
            if not key:
                continue
            if key in active_session_keys:
                continue
            # One mutation at a time on a session file: a fold in flight or a
            # strip already scheduled for this key wins the pass.
            if key in self._archiving or key in self._stripping:
                continue
            updated_at = info.get("updated_at")
            if (
                self._strip_idle is not None
                and self._idle_strip_minutes > 0
                and self._is_idle_at_least(updated_at, self._idle_strip_minutes, now)
                and self._has_unstripped_tool_results(key)
            ):
                self._stripping.add(key)
                schedule_background(self._strip_idle_session(key))
                # Let the strip finish before a fold is scheduled against
                # the same file; the fold gets the next pass.
                continue
            if self._is_expired(updated_at, now) and self._has_unarchived_messages(key):
                session = self.sessions.get_or_create(key)
                try:
                    runtime = resolve_runtime(session)
                except (KeyError, ValueError):
                    # Invalid session selections remain recoverable through /model.
                    continue
                self._archiving.add(key)
                schedule_background(self._archive(key, runtime=runtime))

    async def _strip_idle_session(self, key: str) -> None:
        """Shear one idle session's stale tool results (Evans 2026-11-14).

        The handler owns the sibling, the ledger and the placeholder rule;
        this only decides *when*. Nothing is in flight for an idle session,
        so the handler is asked for the whole stale set (keep_recent=0) and
        allowed past the in-flight guard.
        """
        if self._strip_idle is None:
            return
        try:
            session = self.sessions.get_or_create(key)
            # Re-check idleness under the session we are about to edit: a
            # message can arrive between the scan and this call, and a
            # session that woke up has a working set again.
            if not self._is_idle_at_least(
                session.updated_at, self._idle_strip_minutes, datetime.now(),
            ):
                return
            if not any(
                message.get("role") == "tool"
                and message.get("content") != _strip_placeholder()
                for message in session.messages
            ):
                return
            outcome = await self._strip_idle(session)
            if getattr(outcome, "status", None) == "stripped":
                logger.info("Idle strip for {}: {}", key, outcome.reason)
        except Exception:
            logger.exception("Idle strip: failed for {}", key)
        finally:
            self._stripping.discard(key)

    async def _archive(self, key: str, *, runtime: LLMRuntime) -> None:
        try:
            summary = await self.consolidator.compact_idle_session(
                key,
                runtime=runtime,
                events=self._bind_events(key) if self._bind_events else NO_EVENTS,
            )
            if summary:
                session = self.sessions.get_or_create(key)
                stored = session_summary_from_metadata(
                    session.metadata,
                    fallback_last_active=session.updated_at,
                )
                if stored is not None:
                    self._summaries[key] = stored
        except Exception:
            logger.exception("Auto-compact: failed for {}", key)
        finally:
            self._archiving.discard(key)

    def prepare_session(self, session: Session, key: str) -> tuple[Session, SessionSummary | None]:
        if key in self._archiving or self._is_expired(session.updated_at):
            logger.info("Auto-compact: reloading session {} (archiving={})", key, key in self._archiving)
            session = self.sessions.get_or_create(key)
        # Hot path: summary from in-memory dict (process hasn't restarted).
        entry = self._summaries.pop(key, None)
        if entry:
            return session, entry
        # Cold path: summary persisted in session metadata (process restarted).
        # Persisted metadata may outlive schema changes; a malformed summary must
        # not abort turn preparation.
        return session, session_summary_from_metadata(
            session.metadata,
            fallback_last_active=session.updated_at,
        )
