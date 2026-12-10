"""Gateway delivery loop for local triggers."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from loguru import logger

from nanobot.agent.automation_turns import AutomationTurnError
from nanobot.bus.events import InboundMessage, OutboundMessage
from nanobot.triggers.local_session_turns import LOCAL_TRIGGER_META
from nanobot.triggers.local_store import LocalTriggerStore
from nanobot.triggers.local_types import LocalTrigger, TriggerDelivery
from nanobot.webui.metadata import WEBUI_MESSAGE_SOURCE_METADATA_KEY, WEBUI_TURN_METADATA_KEY


async def run_local_trigger_queue(
    *,
    store: LocalTriggerStore,
    submit_turn: Callable[[InboundMessage], Awaitable[OutboundMessage | None]] | None = None,
    is_channel_enabled: Callable[[str], bool],
    after_delivery_ok: Callable[[LocalTriggerStore, LocalTrigger, TriggerDelivery, str, Callable], Any] | None = None,
    is_delivery_stale: Callable[[LocalTrigger, TriggerDelivery], bool] | None = None,
    deal_stage_for: Callable[[str], dict[str, Any] | None] | None = None,
    poll_interval_s: float = 0.5,
    batch_size: int = 20,
) -> None:
    """Poll local trigger deliveries and submit them as session turns.

    after_delivery_ok, when given, runs after each successful delivery —
    the Deal session chain (nanobot/agent/deal.py) hangs its three stages
    off completed folds and completed deal days.

    is_delivery_stale, when given, is asked before a page is turned into a
    turn. True means the page must NOT run: it was minted before the thing it
    was minted for already happened. The delivery is recorded as
    ``stale-skipped`` and completed, never re-queued — the alternative is a
    second fold prompt into a session that has just cleared, and the victim of
    that is a fresh Deal day (the-townline #16, 2026-12-05)."""
    if submit_turn is None:
        raise ValueError("run_local_trigger_queue requires submit_turn")
    logger.info("Local trigger queue started")
    logger.info(
        "Local trigger queue: stranded-page sweep active — re-reads processing/ when the queue is idle"
    )
    recovered = store.recover_processing_deliveries()
    if recovered:
        logger.warning(
            "Trigger: recovered {} interrupted delivery file(s) from processing",
            recovered,
        )

    # One task per delivery, chained by session (#163, 2026-12-08). Until now the
    # loop awaited each delivery inline, so a 68-second entry render or a long
    # fold/day turn held every other resident's wake behind it — measured waits of
    # 15-20 minutes. Different sessions no longer wait for each other. The SAME
    # session still does: a delivery awaits its session's previous task before it
    # runs, so a session's turns stay serial and in claim order, and
    # after_delivery_ok (the fold -> day -> tidy chain) runs inside that chain.
    session_tail: dict[str, asyncio.Task] = {}
    inflight: dict[str, asyncio.Task] = {}

    # Ownership publication (#1042): a read-only artifact so the observers can
    # tell "held by this runner" from "abandoned by a dead task". It is written
    # here and read by tools only — no delivery decision consults it, because a
    # stale copy must never be permission to requeue.
    owner_pid = os.getpid()
    owner_started_at_ms = int(time.time() * 1000)

    def _proc_start_ticks(pid: int) -> int | None:
        """The process's start token: /proc/<pid>/stat field 22 (starttime).

        This, not the pid alone, is the identity: a reused pid is a different
        process with a different token, and comparing tokens is exact where a
        timestamp comparison needs a tolerance that is itself a guess.
        """
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
                fields = f.read().rsplit(")", 1)[1].split()
            return int(fields[19])
        except Exception:
            return None

    owner_start_ticks = _proc_start_ticks(owner_pid)

    def _publish_owner(*, closed: bool = False) -> None:
        try:
            store.write_runner_owner({
                "version": 1,
                "pid": owner_pid,
                "pid_start_ticks": owner_start_ticks,
                "started_at_ms": owner_started_at_ms,
                "updated_at_ms": int(time.time() * 1000),
                "inflight": sorted(inflight),
                "closed": closed,
            })
        except Exception:
            logger.exception("Trigger: could not publish runner ownership")

    async def _sleep_or_drain() -> None:
        """The loop's only await outside the per-delivery tasks, and so the only
        place cancellation lands. Drain first: a cancelled delivery takes its own
        interrupted/retry path rather than vanishing with a claimed page."""
        try:
            await asyncio.sleep(poll_interval_s)
        except asyncio.CancelledError:
            for task in list(inflight.values()):
                task.cancel()
            if inflight:
                await asyncio.gather(*inflight.values(), return_exceptions=True)
            _publish_owner(closed=True)
            raise

    while True:
        deliveries = store.claim_deliveries(limit=batch_size)
        if not deliveries:
            # Nothing to claim, but with concurrency that no longer means nothing
            # is running: a 68-second render or a long fold can still be in flight.
            # The stranded sweep may only run when NO task is in flight, because
            # requeue_stranded_deliveries treats a 'processing' record as
            # abandoned — it would requeue a page out from under its own turn.
            if not inflight:
                stranded = store.requeue_stranded_deliveries(exclude=set(inflight))
                if stranded:
                    logger.warning(
                        "Trigger: requeued {} stranded delivery file(s) from processing",
                        stranded,
                    )
            await _sleep_or_drain()
            continue

        for delivery in deliveries:
            key = _delivery_session_key(store, delivery)
            prior = session_tail.get(key)
            task = asyncio.create_task(
                _run_after(
                    prior,
                    store,
                    delivery,
                    submit_turn=submit_turn,
                    is_channel_enabled=is_channel_enabled,
                    after_delivery_ok=after_delivery_ok,
                    is_delivery_stale=is_delivery_stale,
                    deal_stage_for=deal_stage_for,
                )
            )
            session_tail[key] = task
            inflight[delivery.id] = task

            def _forget(t: asyncio.Task, _id: str = delivery.id, _key: str = key) -> None:
                inflight.pop(_id, None)
                if session_tail.get(_key) is t:
                    session_tail.pop(_key, None)
                _publish_owner()

            task.add_done_callback(_forget)

        _publish_owner()

        # Yield. The claim path is synchronous, so without an await here the
        # tasks above would never start and the loop would spin on file reads.
        await _sleep_or_drain()


def _delivery_session_key(store: LocalTriggerStore, delivery: TriggerDelivery) -> str:
    """The key that serializes deliveries. Its own session, or its own id.

    A delivery whose trigger cannot be read still runs (and fails as terminal
    inside _run_delivery_now); giving it its own chain means a broken page can
    never block a real session's queue.
    """
    try:
        trigger = store.get(delivery.trigger_id)
        key = getattr(trigger, "session_key", "") if trigger is not None else ""
        if key:
            return str(key)
    except Exception:
        pass
    return f"delivery:{delivery.id}"


async def _run_after(
    prior: asyncio.Task | None,
    store: LocalTriggerStore,
    delivery: TriggerDelivery,
    **kwargs: Any,
) -> None:
    """Wait for this session's previous delivery, then run this one.

    The chain is what keeps a session serial and ordered: tasks are created in
    claim order, and each waits for its session's tail. A prior failure is not
    re-raised here — it recorded itself, and one bad delivery must not cancel the
    next one for the same session.
    """
    if prior is not None:
        try:
            await prior
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
    await _run_delivery_now(store, delivery, **kwargs)


async def _run_delivery_now(
    store: LocalTriggerStore,
    delivery: TriggerDelivery,
    *,
    submit_turn: Callable[[InboundMessage], Awaitable[OutboundMessage | None]],
    is_channel_enabled: Callable[[str], bool],
    after_delivery_ok: Callable[[LocalTriggerStore, LocalTrigger, TriggerDelivery, str, Callable], Any] | None = None,
    is_delivery_stale: Callable[[LocalTrigger, TriggerDelivery], bool] | None = None,
    deal_stage_for: Callable[[str], dict[str, Any] | None] | None = None,
) -> None:
    """One delivery's whole life, moved out of the loop unchanged.

    Extracted so the claim loop can hand it to a task instead of awaiting it.
    Every branch below still records what happened; nothing decides differently.
    """
    try:
        await _deliver_delivery(
            store,
            delivery,
            submit_turn=submit_turn,
            is_channel_enabled=is_channel_enabled,
            after_delivery_ok=after_delivery_ok,
            is_delivery_stale=is_delivery_stale,
        )
        store.complete_delivery(delivery)
    except asyncio.CancelledError as exc:
        # A delivery whose TURN already finished but whose after-delivery chain
        # (fold -> day -> tidy) was still running must NOT be re-queued: the
        # page's work is done, and re-delivering it re-runs a finished turn.
        # Measured 2026-12-10 05:47: a fold page whose turn closed at 05:03 was
        # retried at shutdown because its day chain outlived it, and the resident
        # folded a second time. A double fold is destructive; a late page is not.
        if store.run_record_status(delivery) in ("ok", "error"):
            # #1030, desk ruling 2026-12-10: the record carries the Deal stage it
            # was cut at, or an explicit `unknown`. The stage is owned by deal.py;
            # this runner never reads session metadata itself. A callback that
            # cannot answer degrades to `unknown`, loudly and in the record.
            stage = _deal_stage_label(store, delivery, deal_stage_for)
            logger.warning(
                "Trigger: delivery {} was cancelled AFTER its turn finished (deal stage: {}); "
                "completing it rather than re-queuing (after-delivery chain cut)",
                delivery.id,
                stage,
            )
            _write_delivery_run_record(
                store,
                delivery,
                status="ok",
                extra={"deal_stage": stage, "deal_stage_at_ms": int(time.time() * 1000)},
            )
            store.complete_delivery(delivery)
            raise
        store.retry_delivery(delivery, str(exc) or exc.__class__.__name__)
        _write_delivery_run_record(
            store,
            delivery,
            status="interrupted",
            error=str(exc) or exc.__class__.__name__,
        )
        raise
    except _TerminalDeliveryError as exc:
        store.record_delivery(
            delivery.trigger_id,
            status="error",
            error=str(exc),
            run_at_ms=delivery.created_at_ms,
        )
        _write_delivery_run_record(
            store,
            delivery,
            status="error",
            error=str(exc),
        )
        store.complete_delivery(delivery)
        logger.warning(
            "Trigger: dropped delivery {} for {}: {}",
            delivery.id,
            delivery.trigger_id,
            exc,
        )
    except AutomationTurnError as exc:
        error = str(exc) or exc.__class__.__name__
        store.record_delivery(
            delivery.trigger_id,
            status="error",
            error=error,
            run_at_ms=delivery.created_at_ms,
        )
        _write_delivery_run_record(
            store,
            delivery,
            status="error",
            error=error,
        )
        store.complete_delivery(delivery)
        logger.warning(
            "Trigger: delivery {} for {} reached the agent but failed: {}",
            delivery.id,
            delivery.trigger_id,
            error,
        )
    except Exception as exc:
        error = str(exc) or exc.__class__.__name__
        retried = store.retry_delivery(delivery, error)
        _write_delivery_run_record(
            store,
            delivery,
            status="retrying" if retried else "error",
            error=error,
        )
        store.record_delivery(
            delivery.trigger_id,
            status="error",
            error=error,
            run_at_ms=delivery.created_at_ms,
        )
        logger.exception(
            "Trigger: failed delivery {} for {}{}",
            delivery.id,
            delivery.trigger_id,
            "; queued retry" if retried else "; moved to failed queue",
        )


class _TerminalDeliveryError(RuntimeError):
    pass


async def _deliver_delivery(
    store: LocalTriggerStore,
    delivery: TriggerDelivery,
    *,
    submit_turn: Callable[[InboundMessage], Awaitable[OutboundMessage | None]],
    is_channel_enabled: Callable[[str], bool],
    after_delivery_ok: Callable[[LocalTriggerStore, LocalTrigger, TriggerDelivery, str, Callable], Any] | None = None,
    is_delivery_stale: Callable[[LocalTrigger, TriggerDelivery], bool] | None = None,
) -> None:
    trigger = store.get(delivery.trigger_id)
    if trigger is None:
        raise _TerminalDeliveryError("trigger not found")
    if not trigger.enabled:
        raise _TerminalDeliveryError("trigger is disabled")
    if not is_channel_enabled(trigger.channel):
        raise _TerminalDeliveryError(f"target channel is not enabled: {trigger.channel}")

    # The last inch of the duplicate-fold guard. The beat will not mint a second
    # page while one is on file, and it holds a queued page the session has
    # already folded past; this catches the page that was already CLAIMED when
    # the goodnight landed. Delivering it would fold a resident that has just
    # cleared — one wasted turn at best, a cleared fresh Deal day at worst.
    if is_delivery_stale is not None and is_delivery_stale(trigger, delivery):
        logger.warning(
            "Trigger: skipping delivery {} for {}: the session folded after this "
            "page was minted (stale-skipped, not re-queued)",
            delivery.id,
            delivery.trigger_id,
        )
        _write_delivery_run_record(
            store,
            delivery,
            trigger=trigger,
            status="stale-skipped",
            error="session folded after this page was minted",
        )
        return

    store.write_delivery_run_record(delivery, trigger=trigger, status="processing")
    msg = InboundMessage(
        channel=trigger.channel,
        sender_id=trigger.sender_id,
        chat_id=trigger.chat_id,
        content=delivery.content,
        metadata=_delivery_metadata(trigger, delivery),
        session_key_override=trigger.session_key,
    )
    response = await submit_turn(msg)
    store.record_delivery(
        trigger.id,
        status="ok",
        run_at_ms=delivery.created_at_ms,
    )
    _write_delivery_run_record(
        store,
        delivery,
        trigger=trigger,
        status="ok",
        response=response.content if response else "",
    )
    if after_delivery_ok is not None:
        try:
            await after_delivery_ok(store, trigger, delivery, response.content if response else "", submit_turn)
        except Exception:
            logger.exception(
                "Trigger: after-delivery hook failed for {}", delivery.id,
            )


def _deal_stage_label(
    store: LocalTriggerStore,
    delivery: TriggerDelivery,
    deal_stage_for: Callable[[str], dict[str, Any] | None] | None,
) -> str:
    """The Deal stage this delivery was cut at, or an explicit ``unknown``.

    deal.py owns the stage; this asks, and never reads session metadata itself
    (#1030, desk ruling 2026-12-10). No callback, no trigger, a raised error or a
    stage with no name all answer ``unknown`` — a silent '' would look like a
    stage that is not recorded, which is the fault this field exists to end.
    """
    if deal_stage_for is None:
        return "unknown"
    try:
        trigger = store.get(delivery.trigger_id)
        session_key = getattr(trigger, "session_key", None)
        if not session_key:
            return "unknown"
        stage = deal_stage_for(session_key)
    except Exception:
        logger.exception("Trigger: deal stage read failed for delivery {}", delivery.id)
        return "unknown"
    value = stage.get("stage") if isinstance(stage, dict) else None
    return value if isinstance(value, str) and value else "unknown"


def _write_delivery_run_record(
    store: LocalTriggerStore,
    delivery: TriggerDelivery,
    *,
    status: str,
    trigger: LocalTrigger | None = None,
    error: str | None = None,
    response: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    try:
        store.write_delivery_run_record(
            delivery,
            trigger=trigger,
            status=status,
            error=error,
            response=response,
            extra=extra,
        )
    except Exception:
        logger.exception(
            "Trigger: failed to write run record for delivery {}",
            delivery.id,
        )


def _delivery_metadata(trigger: LocalTrigger, delivery: TriggerDelivery) -> dict[str, Any]:
    metadata = dict(trigger.origin_metadata or {})
    metadata[LOCAL_TRIGGER_META] = {
        "trigger_id": trigger.id,
        "trigger_name": trigger.name,
        "delivery_id": delivery.id,
        "created_at_ms": delivery.created_at_ms,
        "persist_content": _history_content(trigger, delivery),
    }
    if trigger.channel == "websocket":
        metadata.pop(WEBUI_TURN_METADATA_KEY, None)
        metadata[WEBUI_TURN_METADATA_KEY] = f"trigger:{trigger.id}:{uuid.uuid4().hex}"
        source: dict[str, str] = {"kind": "local_trigger"}
        if trigger.name:
            source["label"] = trigger.name
        metadata[WEBUI_MESSAGE_SOURCE_METADATA_KEY] = source
    return metadata


def _history_content(trigger: LocalTrigger, delivery: TriggerDelivery) -> str:
    label = trigger.name.strip() if trigger.name else trigger.id
    return f"Local trigger received: {label}\n\n{delivery.content}"
