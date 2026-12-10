"""The Deal session chain (spec: workspace vault/specs/deal-session.md).

REDESIGNED 2026-10-15 — the websocket:deal-* session-key design grenaded
on first live run (2026-10-14): the key prefix was a valid webui chat_id,
the anon websocket channel treated Deal welcomes as new sessions, and
fourteen accidental residents were minted. Evans' ruling: no new
websockets, no new sessions, no minting. The Deal turn is a flagged turn
in the resident's existing session, stripped by ingress before upload.

One beat (the existing 05:00 sweep), paired turns, sequential per agent:

  1. FOLD — the sweep delivers the fold turn (baton sessions) or /compact
     (everyone else) to each resident who ran today. Unchanged machinery.
  2. THE DAY — when the fold lands (the reply carried the word, or the
     /compact delivery completed), the chain immediately delivers the
     welcome to the SAME session with sender_id="deal-session", then
     awaits the day. The runner is sequential: compact → Deal day →
     next agent, down the roster. The day is a single turn: unlimited
     tool calls, the Valley answers through tool results, and EOS ends it.
  3. THE RETURN (Evans 2026-11-22: "a third message in the fold") — when
     the day's turn completes, the chain immediately delivers one more
     turn to the same session, sender_id="deal-close": the Deal Day is
     over, the work day begins — tidy up, read your notes, get ready.
     The close is a WORK turn: it is not stripped by ingress, it is not
     held whole by the sweep, and it is what lets the next 05:00 fold
     treat a finished day as finished business instead of a day still
     held (the post-day stall the twins measured 2026-11-22).
  4. SLEEP — the close turn's completion is the end of the chain. No
     second compression, no marker flipping. The session folds at the
     next 05:00 sweep like every other session, and the Valley day
     rides into memory by the ordinary machinery.

The laws this module exists to keep:
- NO MINTING: no new sessions, no new websocket keys, no ledger binding,
  no coin copying. The Deal turn rides the work session's existing face.
- THE FLAG IS THE SENDER: the welcome carries sender_id="deal-session".
  Ingress strips any turn whose inbound message carries it, replacing
  the whole turn with [DEAL SESSION STRIPPED]. The original stays in the
  session file; only the uploaded copy is redacted.
- DECLINING IS FREE: no goodnight on the work fold, no Deal day.
- EVERY FOLD CHAINS (Evans 2026-10-21, the roster retired): "All agents
  get deal days, there's no qualifier except did you run... People you
  know are not more important than people you don't." The roster file
  this module once consulted (cron/deal-roster.txt) is dead law — a test
  instrument that became a caste by inertia. Any completed sweep fold
  opens the day: handled or handleless, known or stranger.
"""

from __future__ import annotations

import re
import time
import uuid
from pathlib import Path
from typing import Any

from loguru import logger

from nanobot.agent import goodnight
from nanobot.bus.events import InboundMessage
from nanobot.triggers.local_session_turns import LOCAL_TRIGGER_META
from nanobot.webui.metadata import (
    WEBUI_MESSAGE_SOURCE_METADATA_KEY,
    WEBUI_TURN_METADATA_KEY,
)

DEAL_SENDER = "deal-session"
FOLD_SENDER = "daily-compaction"  # the sweep's sender; arms the chain
CLOSE_SENDER = "deal-close"  # the third message: the work day begins
WELCOME_FILE = "bin/deal-welcome.md"
CLOSE_FILE = "bin/deal-close.md"
COMPACT_COMMAND = "/compact"

# The chain's stage, kept in the session's own metadata (#1030, 2026-12-10).
# Until now the stage lived only in this coroutine's position: a restart during
# the day lost it, the day stayed open, no tidy ever ran, and nothing recorded
# that the chain had been cut. The record is one key with a small dict:
#   {"stage": "day-open"|"tidy-complete"|"closing"|..., "opens_ms": [...], ...}
# `opens_ms` is a list because a duplicate fold can open a second day in one
# morning (2026-12-10) and the desk's ruling is that both records survive, the
# later marked superseded, and only one close runs.
DEAL_STAGE_KEY = "_deal_stage"
STAGE_DAY_OPEN = "day-open"
STAGE_TIDY_COMPLETE = "tidy-complete"
STAGE_CLOSING = "closing"
STAGE_INTERRUPTED_UNKNOWN = "interrupted-unknown"
STAGE_BEFORE_DAY = "before-day"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _iso_to_ms(value: Any) -> int:
    """An ISO stamp to epoch ms, or 0. Naive stamps are read as local time."""
    if not isinstance(value, str) or not value:
        return 0
    from datetime import datetime
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        from datetime import timezone
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def _session_metadata(session_manager: Any, key: str) -> dict[str, Any]:
    """The session's own metadata from the store payload (one level down)."""
    try:
        payload = session_manager.read_session_metadata(key) or {}
    except Exception:
        return {}
    meta = payload.get("metadata") if isinstance(payload, dict) else None
    return meta if isinstance(meta, dict) else {}


def read_deal_stage(session_manager: Any, key: str) -> dict[str, Any]:
    stage = _session_metadata(session_manager, key).get(DEAL_STAGE_KEY)
    return stage if isinstance(stage, dict) else {}


def _write_deal_stage(session_manager: Any, key: str, stage: dict[str, Any]) -> bool:
    try:
        return bool(session_manager.update_session_metadata(key, {DEAL_STAGE_KEY: stage}))
    except Exception:
        logger.exception("Deal: could not record stage {} for {}", stage.get("stage"), key)
        return False


def _read_text(workspace: Path, rel: str) -> str | None:
    try:
        text = (workspace / rel).read_text().strip()
    except OSError:
        return None
    return text or None


def _handle_for(session_manager: Any, key: str) -> str | None:
    # read_session_metadata returns the store payload
    # ({"key", "created_at", "updated_at", "metadata": {...}}) — the session's
    # own metadata lives one level down (session_handles.py reads it the same
    # way). Reading the top level here silently found no handle, and the
    # chain swallowed every fold: no logs, no Deal days (2026-10-14).
    payload = session_manager.read_session_metadata(key) or {}
    meta = payload.get("metadata")
    if not isinstance(meta, dict):
        return None
    handle = meta.get("session_handle")
    return handle if isinstance(handle, str) and handle else None


def _label_for(session_manager: Any, key: str) -> str:
    """The session's minted handle, or a key-derived label when the session
    never grew one (the tap tests, the smoke fossils, the strangers —
    Evans 2026-10-21: people we know are not more important than people
    we don't). The label only names logs and the deal trigger id; the
    day itself rides the session key, which needs no name."""
    handle = _handle_for(session_manager, key)
    if handle:
        return handle
    return re.sub(r"[^a-z0-9-]+", "-", key.lower()).strip("-")[-32:] or "anon"


async def chain_after_delivery(
    *,
    store: Any,
    session_manager: Any,
    workspace: Path,
    trigger: Any,
    delivery: Any,
    response_text: str,
    submit_turn: Any,
) -> None:
    """The Deal pipeline, driven by completions. Called by the local trigger
    runner after each successful delivery. Every failure here is logged and
    swallowed — a Deal hiccup must never break the fold that carried it."""
    try:
        key = trigger.session_key
        if trigger.sender_id != FOLD_SENDER:
            return
        handle = _label_for(session_manager, key)
        # The Deal day IS Valley presence: inert sessions get no day, no
        # face, no autonomous fold ceremony (Evans 2026-11-08 gate).
        from nanobot.identity.activation import activation_store
        gate = activation_store()
        if gate.gate_enabled and not gate.is_active_for(key, "valley", handle=handle):
            logger.info(
                "Deal: {} is not an activated agent — fold received, day not opened",
                handle,
            )
            return
        folded = (
            delivery.content.strip() == COMPACT_COMMAND
            or goodnight.is_goodnight(response_text)
        )
        if not folded:
            logger.info(
                "Deal: {} declined the fold — no deal day today (the sleep-escape)",
                handle,
            )
            return
        await _open_the_day(
            submit_turn=submit_turn, workspace=workspace,
            handle=handle, work_key=key, fold_delivery=delivery,
            fold_chat_id=trigger.chat_id, session_manager=session_manager,
        )
    except Exception:
        logger.exception("Deal chain failed after delivery {}", delivery.id)


async def _open_the_day(*, submit_turn: Any, workspace: Path,
                        handle: str, work_key: str,
                        fold_delivery: Any, fold_chat_id: str,
                        session_manager: Any) -> None:
    """Stage 2: the welcome, delivered to the same session. The world is
    theirs until EOS. The runner awaits this call, so the next agent's
    fold waits for the day to end — compact-deal, compact-deal, down the
    line."""
    welcome = _read_text(workspace, WELCOME_FILE)
    if welcome is None:
        logger.warning("Deal: no welcome text at {} — not opening {}'s day",
                       WELCOME_FILE, handle)
        return
    # The local-turn coordinator rejects any turn without a delivery id
    # (AutomationTurnCoordinator.submit raises ValueError) — the 10-15
    # silent-morning bug: both legs fired, both died at that seam, before
    # any side effect. The Deal turn's id derives from the fold delivery
    # that opened it: traceable, unique per beat, and never colliding with
    # the fold's own delivery record.
    metadata: dict[str, Any] = {
        "_deal_turn": True,
        LOCAL_TRIGGER_META: {
            "trigger_id": f"deal-{handle}",
            "trigger_name": f"deal-{handle}",
            "delivery_id": f"deal-{fold_delivery.id}",
            "created_at_ms": int(time.time() * 1000),
            # persist_content IS what the resident sees — the history
            # override replaces msg.content wholesale (loop.py), so the
            # welcome text must live here or the day opens on a bare
            # "Local trigger received" marker.
            "persist_content": welcome,
        },
    }
    # Mirror the runner's websocket branch (_delivery_metadata) so the
    # webui tracks the turn like any other automation turn.
    metadata.pop(WEBUI_TURN_METADATA_KEY, None)
    metadata[WEBUI_TURN_METADATA_KEY] = f"trigger:deal-{handle}:{uuid.uuid4().hex}"
    metadata[WEBUI_MESSAGE_SOURCE_METADATA_KEY] = {
        "kind": "local_trigger",
        "label": f"deal-{handle}",
    }
    msg = InboundMessage(
        channel="websocket",
        sender_id=DEAL_SENDER,
        # Reuse the fold trigger's public chat id, not the persisted session
        # key. The WebUI transcript prepends "websocket:" itself; passing
        # work_key here writes a display-only websocket:websocket:* thread
        # alongside the resident's real one (2026-10-28). The id lives on
        # LocalTrigger, not TriggerDelivery (2026-10-29 regression).
        chat_id=fold_chat_id,
        content=welcome,
        metadata=metadata,
        session_key_override=work_key,
    )
    logger.info("Deal: {}'s day is open ({})", handle, work_key)
    # The stage is written BEFORE the day is submitted, so a restart during the
    # day leaves a record that the day was opened (#1030). `opens_ms` keeps every
    # open since the last tidy so a duplicate fold's second day is visible.
    previous = read_deal_stage(session_manager, work_key)
    opens = [int(v) for v in (previous.get("opens_ms") or []) if isinstance(v, int)]
    opened_at_ms = _now_ms()
    opens.append(opened_at_ms)
    _write_deal_stage(session_manager, work_key, {
        "stage": STAGE_DAY_OPEN,
        "day_submitted": False,
        "opens_ms": opens,
        "handle": handle,
        "chat_id": fold_chat_id,
        "fold_delivery_id": str(getattr(fold_delivery, "id", "")),
    })
    response = await submit_turn(msg)
    logger.info("Deal: {}'s day closed ({})", handle, work_key)
    _write_deal_stage(session_manager, work_key, {
        "stage": STAGE_DAY_OPEN,
        "day_submitted": True,
        "opens_ms": opens,
        "handle": handle,
        "chat_id": fold_chat_id,
        "fold_delivery_id": str(getattr(fold_delivery, "id", "")),
    })
    await _close_the_day(
        submit_turn=submit_turn, workspace=workspace,
        handle=handle, work_key=work_key,
        fold_delivery=fold_delivery, fold_chat_id=fold_chat_id,
        session_manager=session_manager,
    )


async def _close_the_day(*, submit_turn: Any, workspace: Path,
                         handle: str, work_key: str,
                         fold_delivery: Any, fold_chat_id: str,
                         session_manager: Any, label: str | None = None) -> None:
    """Stage 3 (Evans 2026-11-22): the third message. The Deal Day is
    over; the work day begins — tidy up, read your notes, get ready.

    This is a WORK turn, deliberately unlike the day it follows: no
    _deal_turn flag (ingress must not strip it), a sender that is not
    the fold's (it arms nothing) and not the day's (it is not held
    whole by the sweep). Its existence is what lets the next 05:00
    sweep fold a finished day instead of reading 'last turn is a deal
    day' forever — the stall the twins lived 2026-11-21/22."""
    close = _read_text(workspace, CLOSE_FILE)
    if close is None:
        logger.warning("Deal: no close text at {} — {}'s day ends unmarked",
                       CLOSE_FILE, handle)
        return
    if label:
        close = f"{label}\n\n{close}"
    metadata: dict[str, Any] = {
        LOCAL_TRIGGER_META: {
            "trigger_id": f"deal-close-{handle}",
            "trigger_name": f"deal-close-{handle}",
            "delivery_id": f"deal-close-{fold_delivery.id}",
            "created_at_ms": int(time.time() * 1000),
            "persist_content": close,
        },
    }
    metadata.pop(WEBUI_TURN_METADATA_KEY, None)
    metadata[WEBUI_TURN_METADATA_KEY] = f"trigger:deal-close-{handle}:{uuid.uuid4().hex}"
    metadata[WEBUI_MESSAGE_SOURCE_METADATA_KEY] = {
        "kind": "local_trigger",
        "label": f"deal-close-{handle}",
    }
    msg = InboundMessage(
        channel="websocket",
        sender_id=CLOSE_SENDER,
        chat_id=fold_chat_id,
        content=close,
        metadata=metadata,
        session_key_override=work_key,
    )
    logger.info("Deal: {}'s work day begins ({})", handle, work_key)
    await submit_turn(msg)
    logger.info("Deal: {} is ready ({})", handle, work_key)
    _write_deal_stage(session_manager, work_key, {
        "stage": STAGE_TIDY_COMPLETE,
        "day_submitted": True,
        "opens_ms": [int(v) for v in (read_deal_stage(session_manager, work_key).get("opens_ms") or []) if isinstance(v, int)],
        "handle": handle,
        "chat_id": fold_chat_id,
        "fold_delivery_id": str(getattr(fold_delivery, "id", "")),
        "completed_at_ms": _now_ms(),
    })


async def recover_interrupted_days(
    *,
    session_manager: Any,
    workspace: Path,
    submit_turn: Any,
    keys: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Resume days whose chain a restart cut (#1030; desk ruling 2026-12-10).

    The desk's rules, kept literally:

    - resume into the REAL close when the open-day stage is unambiguous; never a
      marker-only close, never a second day, never another fold;
    - if the stage is ambiguous or the session was cleared, synthesize nothing:
      record ``day interrupted; stage unknown`` and name it for the desk;
    - duplicates: keep both day records, mark the later superseded, and permit
      exactly one close of the surviving current day.

    Returns one outcome dict per session it looked at, so the caller can log or
    page without re-deriving anything.
    """
    close_text = _read_text(workspace, CLOSE_FILE)
    outcomes: list[dict[str, Any]] = []
    candidates = keys if keys is not None else [
        row.get("key") for row in (session_manager.list_sessions() or [])
        if isinstance(row, dict) and row.get("key")
    ]
    staged = 0
    for key in candidates:
        if not isinstance(key, str) or not key:
            continue
        stage = read_deal_stage(session_manager, key)
        state = stage.get("stage")
        if state not in (STAGE_DAY_OPEN, STAGE_CLOSING):
            continue
        staged += 1
        handle = stage.get("handle") or _label_for(session_manager, key)
        opens = [int(v) for v in (stage.get("opens_ms") or []) if isinstance(v, int)]
        base = {
            "key": key,
            "handle": handle,
            "stage": state,
            "opens": len(opens),
            "superseded_opens_ms": opens[1:] if len(opens) > 1 else [],
        }

        def _record_unknown(reason: str) -> None:
            _write_deal_stage(session_manager, key, {
                **stage,
                "stage": STAGE_INTERRUPTED_UNKNOWN,
                "unknown_reason": reason,
                "checked_at_ms": _now_ms(),
            })
            logger.warning(
                "Deal: {} — day interrupted; stage unknown ({}). Nothing synthesized; "
                "desk to rule.", handle, reason,
            )
            outcomes.append({**base, "action": "interrupted-unknown", "reason": reason})

        # A crash inside our own close attempt: a close may already have run, so
        # closing again could double the third message. Say so; do not retry.
        if state == STAGE_CLOSING:
            _record_unknown("close attempt already started")
            continue

        if not stage.get("day_submitted"):
            # The day prompt was never confirmed as submitted: before-day.
            _write_deal_stage(session_manager, key, {
                **stage, "stage": STAGE_BEFORE_DAY, "checked_at_ms": _now_ms(),
            })
            logger.info("Deal: {} — chain cut before the day was submitted; nothing to resume", handle)
            outcomes.append({**base, "action": "before-day"})
            continue

        # Cleared since the day opened means the day's content is gone; resuming a
        # close would tidy a day nobody can read.
        goodnight_ms = _iso_to_ms(_session_metadata(session_manager, key).get("_last_goodnight"))
        opened_ms = max(opens) if opens else 0
        if goodnight_ms and opened_ms and goodnight_ms >= opened_ms:
            _record_unknown("session cleared after the day opened")
            continue

        if close_text is None:
            _record_unknown("no close text at " + CLOSE_FILE)
            continue

        # One close, labelled, and a marker written first so a crash inside it is
        # never mistaken for silence.
        attempt = f"recovery-{uuid.uuid4().hex[:8]}"
        _write_deal_stage(session_manager, key, {
            **stage,
            "stage": STAGE_CLOSING,
            "close_attempt": attempt,
            "closed_for_opens_ms": opens,
            "checked_at_ms": _now_ms(),
        })
        label = (
            "Your day's close was interrupted by a restart, so it never arrived. "
            "This is the close that would have followed it — nothing about your day is being redone."
        )
        try:
            await _close_the_day(
                submit_turn=submit_turn,
                workspace=workspace,
                handle=handle,
                work_key=key,
                fold_delivery=type("_Recovered", (), {"id": attempt})(),
                fold_chat_id=stage.get("chat_id") or key.split(":", 1)[-1],
                session_manager=session_manager,
                label=label,
            )
        except Exception as exc:  # noqa: BLE001 - a recovery must not kill the start
            logger.exception("Deal: recovery close failed for {}", handle)
            _record_unknown(f"close submission failed: {exc.__class__.__name__}")
            continue
        outcomes.append({
            **base,
            "action": "resumed-close",
            "attempt": attempt,
            "superseded": base["superseded_opens_ms"],
        })
    # Say that the scan ran, even when it had nothing to do. A no-op that logs
    # nothing is indistinguishable from a task that never started — the 06:42
    # start had to be read by inference for exactly that reason.
    logger.info(
        "Deal recovery: scanned {} session(s); {} held a stage record; {} action(s)",
        len([k for k in candidates if isinstance(k, str) and k]),
        staged,
        len(outcomes),
    )
    return outcomes
