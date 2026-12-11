from __future__ import annotations

import asyncio
import errno
import json
import os
from contextlib import suppress
from pathlib import Path

import pytest

from nanobot.agent.automation_turns import AutomationTurnError
from nanobot.bus.events import InboundMessage, OutboundMessage
from nanobot.triggers.local_runner import run_local_trigger_queue
from nanobot.triggers.local_store import LocalTriggerStore, TriggerDisabledError
from nanobot.triggers.local_types import LocalTrigger, TriggerDelivery
from nanobot.webui.metadata import WEBUI_MESSAGE_SOURCE_METADATA_KEY, WEBUI_TURN_METADATA_KEY


def _channel_is_enabled(_name: str) -> bool:
    return True


def _write_delivery_file(path: Path, *, trigger_id: str, delivery_id: str) -> None:
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "delivery": {
                    "id": delivery_id,
                    "triggerId": trigger_id,
                    "content": "queued",
                    "createdAtMs": 1,
                    "attempts": 0,
                    "lastError": None,
                },
            }
        ),
        encoding="utf-8",
    )


def _read_run_record(store: LocalTriggerStore, run_id: str) -> dict:
    return json.loads((store.runs_dir / f"{run_id}.json").read_text(encoding="utf-8"))


def test_trigger_store_allows_multiple_triggers_per_session(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)

    first = store.create(
        name="PR review",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    second = store.create(
        name="CI summary",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )

    triggers = store.list_for_session("websocket:chat-1")
    assert {trigger.id for trigger in triggers} == {first.id, second.id}
    assert first.id.startswith("trg_")
    assert second.id.startswith("trg_")
    assert first.id != second.id


def test_trigger_store_atomic_writes_ignore_unsupported_directory_fsync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared folders may allow opening directories but reject directory fsync."""
    store = LocalTriggerStore(tmp_path)
    real_open = os.open
    real_close = os.close
    real_fsync = os.fsync
    directory_fds: set[int] = set()

    def fake_open(path: str, flags: int, *args: object, **kwargs: object) -> int:
        fd = real_open(path, flags, *args, **kwargs)
        if Path(path).name in {"triggers", "runs"}:
            directory_fds.add(fd)
        return fd

    def fake_fsync(fd: int) -> None:
        if fd in directory_fds:
            raise OSError(errno.EINVAL, "Invalid argument")
        real_fsync(fd)

    def fake_close(fd: int) -> None:
        directory_fds.discard(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", fake_open)
    monkeypatch.setattr(os, "close", fake_close)
    monkeypatch.setattr(os, "fsync", fake_fsync)

    trigger = store.create(
        name="Shared folder safe",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )

    assert store.get(trigger.id) is not None
    delivery = store.enqueue(trigger.id, "queued from shared folder")
    record = _read_run_record(store, delivery.id)
    assert record["content"] == "queued from shared folder"


def test_enqueue_rejects_disabled_trigger(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="Disabled",
        channel="telegram",
        chat_id="123",
        session_key="telegram:123",
    )
    store.enable(trigger.id, enabled=False)

    with pytest.raises(TriggerDisabledError):
        store.enqueue(trigger.id, "Review PR #4502")


def test_enqueue_writes_trigger_run_record(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="PR review",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
        origin_metadata={"webui": True},
    )

    delivery = store.enqueue(trigger.id, "Review PR #4591")

    record = _read_run_record(store, delivery.id)
    assert record["run_id"] == delivery.id
    assert record["kind"] == "local_trigger"
    assert record["status"] == "queued"
    assert record["trigger_id"] == trigger.id
    assert record["trigger_name"] == "PR review"
    assert record["delivery_id"] == delivery.id
    assert record["session_key"] == "websocket:chat-1"
    assert record["channel"] == "websocket"
    assert record["chat_id"] == "chat-1"
    assert record["sender_id"] == "trigger"
    assert record["content"] == "Review PR #4591"
    assert record["origin_metadata"] == {"webui": True}
    assert record["updated_at_ms"] > 0
    stored = store.get(trigger.id)
    assert stored is not None
    assert stored.last_message == "Review PR #4591"


def test_enqueue_rolls_back_delivery_and_audit_when_trigger_save_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="PR review",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )

    def fail_save(_triggers: list[LocalTrigger]) -> None:
        raise OSError("store write failed")

    monkeypatch.setattr(store, "_save_triggers_unlocked", fail_save)

    with pytest.raises(OSError, match="store write failed"):
        store.enqueue(trigger.id, "Review PR #4591")

    assert list(store.inbox_dir.glob("*.json")) == []
    assert list(store.runs_dir.glob("*.json")) == []
    stored = LocalTriggerStore(tmp_path).get(trigger.id)
    assert stored is not None
    assert stored.last_message == ""


def test_delivery_run_record_truncates_large_content_and_response(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="Large audit",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    large_content = "content-" * 1000
    large_response = "response-" * 1000

    delivery = store.enqueue(trigger.id, large_content)
    queued_record = _read_run_record(store, delivery.id)
    assert queued_record["content"].startswith("content-")
    assert queued_record["content"].endswith("\n... (truncated)")
    assert len(queued_record["content"]) < len(large_content)
    stored = store.get(trigger.id)
    assert stored is not None
    assert stored.last_message == queued_record["content"]

    store.write_delivery_run_record(
        delivery,
        trigger=trigger,
        status="ok",
        response=large_response,
    )

    final_record = _read_run_record(store, delivery.id)
    assert final_record["content"].endswith("\n... (truncated)")
    assert final_record["response"].startswith("response-")
    assert final_record["response"].endswith("\n... (truncated)")
    assert len(final_record["response"]) < len(large_response)


# --- the run record's clocks (#1022) -----------------------------------------
#
# 2026-12-10. Two readers of the same four deliveries called the same number
# "attempted" and "claimed" and got 0.0 s and 5m03 s, because `updated_at_ms` is
# stamped on every write and on a `queued` record it equals `created_at_ms`. A
# page nobody had started therefore reported a zero lag. The record now carries
# the dispatch stamp and a dispatch count; `attempts` stays the retry counter it
# always was, and says so in the writer's docstring.

def test_run_record_stamps_the_dispatch_and_leaves_a_queued_page_unstamped(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="clocks",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    delivery = store.enqueue(trigger.id, "queued")

    queued = _read_run_record(store, delivery.id)
    assert queued["status"] == "queued"
    assert "dispatches" not in queued
    assert "dispatched_at_ms" not in queued

    store.write_delivery_run_record(delivery, trigger=trigger, status="processing")
    processing = _read_run_record(store, delivery.id)
    first_dispatch = processing["dispatched_at_ms"]
    assert processing["dispatches"] == 1
    assert first_dispatch >= processing["created_at_ms"]

    store.write_delivery_run_record(delivery, trigger=trigger, status="ok", response="done")
    done = _read_run_record(store, delivery.id)
    assert done["status"] == "ok"
    assert done["dispatches"] == 1
    assert done["dispatched_at_ms"] == first_dispatch  # carried, not re-stamped by the ok write
    assert done["attempts"] == 0  # a completed first dispatch is not a retry


def test_a_requeued_page_counts_a_second_dispatch_and_keeps_the_first_stamp(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="clocks",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    delivery = store.enqueue(trigger.id, "queued")
    claimed = store.claim_deliveries()
    assert len(claimed) == 1
    store.write_delivery_run_record(claimed[0], trigger=trigger, status="processing")
    first_dispatch = _read_run_record(store, delivery.id)["dispatched_at_ms"]

    # The page is claimed, so retry_delivery can put it back in the inbox — this
    # is the stranded/failed path the runner takes, not a second enqueue.
    assert store.retry_delivery(claimed[0], "turn failed") is True
    reclaimed = store.claim_deliveries()
    assert len(reclaimed) == 1
    store.write_delivery_run_record(reclaimed[0], trigger=trigger, status="processing")

    second = _read_run_record(store, delivery.id)
    assert second["dispatches"] == 2
    assert second["dispatched_at_ms"] == first_dispatch
    assert second["attempts"] == 1


def test_delete_removes_delivery_files_for_trigger(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="PR review",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    other = store.create(
        name="CI summary",
        channel="websocket",
        chat_id="chat-2",
        session_key="websocket:chat-2",
    )
    inbox = store.inbox_dir / "1-tdl_inbox.json"
    processing = store.processing_dir / "2-tdl_processing.json"
    failed = store.failed_dir / "3-tdl_failed.json"
    other_inbox = store.inbox_dir / "4-tdl_other.json"
    _write_delivery_file(inbox, trigger_id=trigger.id, delivery_id="tdl_inbox")
    _write_delivery_file(processing, trigger_id=trigger.id, delivery_id="tdl_processing")
    _write_delivery_file(failed, trigger_id=trigger.id, delivery_id="tdl_failed")
    _write_delivery_file(other_inbox, trigger_id=other.id, delivery_id="tdl_other")

    assert store.delete(trigger.id) is True

    assert store.get(trigger.id) is None
    assert not inbox.exists()
    assert not processing.exists()
    assert not failed.exists()
    assert other_inbox.exists()
    assert store.get(other.id) is not None


def test_recover_processing_deliveries_requeues_claimed_delivery(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="PR review",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    store.enqueue(trigger.id, "Review PR #4591")

    claimed = store.claim_deliveries()
    assert len(claimed) == 1
    assert claimed[0].path is not None
    assert claimed[0].path.parent.name == "processing"
    assert LocalTriggerStore(tmp_path).claim_deliveries() == []

    restarted = LocalTriggerStore(tmp_path)
    assert restarted.recover_processing_deliveries() == 1

    reclaimed = restarted.claim_deliveries()
    assert len(reclaimed) == 1
    assert reclaimed[0].trigger_id == trigger.id
    assert reclaimed[0].content == "Review PR #4591"
    assert reclaimed[0].attempts == 1
    assert reclaimed[0].last_error == "delivery was recovered from interrupted processing"


@pytest.mark.asyncio
async def test_local_trigger_queue_submits_bound_inbound_message(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="PR review",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
        origin_metadata={"webui": True, WEBUI_TURN_METADATA_KEY: "old-turn"},
    )
    delivery = store.enqueue(trigger.id, "Review PR #4502")
    submitted: list[InboundMessage] = []

    async def _submit_turn(msg: InboundMessage):
        submitted.append(msg)
        return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id, content="done")

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=_submit_turn,
            is_channel_enabled=_channel_is_enabled,
            poll_interval_s=0.01,
        )
    )
    try:
        for _ in range(100):
            if submitted:
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    assert len(submitted) == 1
    msg = submitted[0]
    assert msg.channel == "websocket"
    assert msg.chat_id == "chat-1"
    assert msg.sender_id == "trigger"
    assert msg.content == "Review PR #4502"
    assert msg.session_key_override == "websocket:chat-1"
    assert msg.metadata[WEBUI_TURN_METADATA_KEY].startswith(f"trigger:{trigger.id}:")
    assert msg.metadata[WEBUI_TURN_METADATA_KEY] != "old-turn"
    assert msg.metadata[WEBUI_MESSAGE_SOURCE_METADATA_KEY] == {
        "kind": "local_trigger",
        "label": "PR review",
    }
    assert msg.metadata["_local_trigger"]["trigger_id"] == trigger.id
    assert (
        msg.metadata["_local_trigger"]["persist_content"]
        == "Local trigger received: PR review\n\nReview PR #4502"
    )

    stored = store.get(trigger.id)
    assert stored is not None
    assert stored.last_status == "ok"
    assert stored.last_run_at_ms is not None
    assert store.claim_deliveries() == []
    record = _read_run_record(store, delivery.id)
    assert record["status"] == "ok"
    assert record["response"] == "done"
    assert record["trigger_id"] == trigger.id


@pytest.mark.asyncio
async def test_local_trigger_queue_rejects_unavailable_target_channel(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="PR review",
        channel="telegram",
        chat_id="chat-1",
        session_key="telegram:chat-1",
    )
    delivery = store.enqueue(trigger.id, "Review PR #4502")
    submitted: list[InboundMessage] = []

    async def _submit_turn(msg: InboundMessage):
        submitted.append(msg)
        return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id, content="done")

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=_submit_turn,
            is_channel_enabled=lambda name: name == "websocket",
            poll_interval_s=0.01,
        )
    )
    try:
        for _ in range(100):
            stored = store.get(trigger.id)
            if stored and stored.last_status == "error":
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    stored = store.get(trigger.id)
    assert submitted == []
    assert stored is not None
    assert stored.last_status == "error"
    assert stored.last_error == "target channel is not enabled: telegram"
    assert store.claim_deliveries() == []
    record = _read_run_record(store, delivery.id)
    assert record["status"] == "error"
    assert record["error"] == "target channel is not enabled: telegram"


@pytest.mark.asyncio
async def test_a_fold_page_the_session_already_folded_past_is_skipped(tmp_path: Path) -> None:
    # #16, the last inch (2026-12-05). The beat will not mint a second page while
    # one is on file and holds a queued page the session has folded past; this is
    # the page that was already CLAIMED when the goodnight landed. Delivering it
    # would fold a resident that has just cleared — a cleared fresh Deal day.
    # Recorded as stale-skipped and COMPLETED: never re-queued, because a
    # re-queued stale page comes back forever.
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="compact-websocket-chat-1",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
        sender_id="daily-compaction",
    )
    delivery = store.enqueue(trigger.id, "It's time for the fold.")
    submitted: list[InboundMessage] = []

    async def _submit_turn(msg: InboundMessage):
        submitted.append(msg)
        return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id, content="done")

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=_submit_turn,
            is_channel_enabled=_channel_is_enabled,
            is_delivery_stale=lambda _trigger, _delivery: True,
            poll_interval_s=0.01,
        )
    )
    try:
        for _ in range(100):
            if not (store.processing_dir / f"{delivery.created_at_ms}-{delivery.id}.json").exists() \
                    and not any(store.inbox_dir.glob("*.json")):
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    assert submitted == []                      # the turn never ran
    assert store.claim_deliveries() == []       # the page was completed, not re-queued
    record = _read_run_record(store, delivery.id)
    assert record["status"] == "stale-skipped"


@pytest.mark.asyncio
async def test_a_fresh_fold_page_is_still_delivered(tmp_path: Path) -> None:
    # The control that makes the row above a measurement: the same trigger and the
    # same page with a staleness check that says "not stale" must run normally.
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="compact-websocket-chat-1",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
        sender_id="daily-compaction",
    )
    delivery = store.enqueue(trigger.id, "It's time for the fold.")
    submitted: list[InboundMessage] = []

    async def _submit_turn(msg: InboundMessage):
        submitted.append(msg)
        return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id, content="done")

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=_submit_turn,
            is_channel_enabled=_channel_is_enabled,
            is_delivery_stale=lambda _trigger, _delivery: False,
            poll_interval_s=0.01,
        )
    )
    try:
        for _ in range(100):
            if submitted:
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    assert len(submitted) == 1
    assert _read_run_record(store, delivery.id)["status"] == "ok"


@pytest.mark.asyncio
async def test_local_trigger_queue_waits_for_submitted_turn_before_ack(
    tmp_path: Path,
) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="CI review",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    delivery = store.enqueue(trigger.id, "Review failed CI")
    submitted: list[InboundMessage] = []
    release = asyncio.Event()

    async def _submit_turn(msg: InboundMessage):
        submitted.append(msg)
        await release.wait()
        return None

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=_submit_turn,
            is_channel_enabled=_channel_is_enabled,
            poll_interval_s=0.01,
        )
    )
    try:
        for _ in range(100):
            if submitted:
                break
            await asyncio.sleep(0.01)

        assert len(submitted) == 1
        assert list(store.processing_dir.glob("*.json"))
        record = _read_run_record(store, delivery.id)
        assert record["status"] == "processing"
        stored = store.get(trigger.id)
        assert stored is not None
        assert stored.last_status is None

        release.set()
        for _ in range(100):
            stored = store.get(trigger.id)
            if stored and stored.last_status == "ok":
                break
            await asyncio.sleep(0.01)

        assert not list(store.processing_dir.glob("*.json"))
        stored = store.get(trigger.id)
        assert stored is not None
        assert stored.last_status == "ok"
        assert store.claim_deliveries() == []
        record = _read_run_record(store, delivery.id)
        assert record["status"] == "ok"
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_local_trigger_queue_requeues_when_submitted_turn_is_interrupted(
    tmp_path: Path,
) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="CI review",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    delivery = store.enqueue(trigger.id, "Review failed CI")
    started = asyncio.Event()

    async def _submit_turn(_msg: InboundMessage):
        started.set()
        await asyncio.Future()

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=_submit_turn,
            is_channel_enabled=_channel_is_enabled,
            poll_interval_s=0.01,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

        reclaimed = store.claim_deliveries()
        assert len(reclaimed) == 1
        assert reclaimed[0].trigger_id == trigger.id
        assert reclaimed[0].attempts == 1
        assert reclaimed[0].last_error == "CancelledError"
        record = _read_run_record(store, delivery.id)
        assert record["status"] == "interrupted"
        assert record["attempts"] == 1
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_local_trigger_queue_does_not_retry_completed_agent_failure(
    tmp_path: Path,
) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="CI review",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    delivery = store.enqueue(trigger.id, "Review failed CI")
    started = asyncio.Event()

    async def _submit_turn(_msg: InboundMessage):
        started.set()
        raise AutomationTurnError("model failed")

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=_submit_turn,
            is_channel_enabled=_channel_is_enabled,
            poll_interval_s=0.01,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        for _ in range(100):
            stored = store.get(trigger.id)
            if stored and stored.last_status == "error":
                break
            await asyncio.sleep(0.01)

        stored = store.get(trigger.id)
        assert stored is not None
        assert stored.last_status == "error"
        assert stored.last_error == "model failed"
        assert store.claim_deliveries() == []
        assert not list(store.processing_dir.glob("*.json"))
        assert not list(store.failed_dir.glob("*.json"))
        record = _read_run_record(store, delivery.id)
        assert record["status"] == "error"
        assert record["error"] == "model failed"
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_local_trigger_queue_recovers_processing_delivery_on_start(
    tmp_path: Path,
) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="PR review",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    store.enqueue(trigger.id, "Review PR #4591")
    assert len(store.claim_deliveries()) == 1
    submitted: list[InboundMessage] = []

    async def _submit_turn(msg: InboundMessage):
        submitted.append(msg)
        return None

    restarted = LocalTriggerStore(tmp_path)
    task = asyncio.create_task(
        run_local_trigger_queue(
            store=restarted,
            submit_turn=_submit_turn,
            is_channel_enabled=_channel_is_enabled,
            poll_interval_s=0.01,
        )
    )
    try:
        for _ in range(100):
            if submitted:
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    assert len(submitted) == 1
    assert submitted[0].content == "Review PR #4591"
    assert submitted[0].metadata["_local_trigger"]["trigger_id"] == trigger.id
    assert restarted.claim_deliveries() == []


def test_local_trigger_from_dict_accepts_null_run_at_ms() -> None:
    trigger = LocalTrigger.from_dict(
        {
            "id": "t1",
            "name": "n",
            "enabled": True,
            "channel": "websocket",
            "chatId": "c1",
            "sessionKey": "websocket:c1",
            "runHistory": [{"runAtMs": None, "status": "ok"}],
            "createdAtMs": None,
            "updatedAtMs": None,
        }
    )
    assert trigger.run_history[0].run_at_ms == 0
    assert trigger.created_at_ms == 0
    assert trigger.updated_at_ms == 0

    delivery = TriggerDelivery.from_dict(
        {
            "id": "d1",
            "triggerId": "t1",
            "content": "hi",
            "createdAtMs": None,
            "attempts": None,
        }
    )
    assert delivery.created_at_ms == 0
    assert delivery.attempts == 0


def test_local_trigger_from_dict_coerces_string_last_run_at_ms() -> None:
    """String lastRunAtMs must coerce to int like cron store ms fields."""
    trigger = LocalTrigger.from_dict(
        {
            "id": "t1",
            "name": "n",
            "enabled": True,
            "channel": "websocket",
            "chatId": "c1",
            "sessionKey": "websocket:c1",
            "lastRunAtMs": "1710000000000",
            "createdAtMs": 1,
            "updatedAtMs": 1,
        }
    )
    assert trigger.last_run_at_ms == 1710000000000
    assert trigger.last_run_at_ms < 1710000000001

    trigger_null = LocalTrigger.from_dict(
        {
            "id": "t2",
            "name": "n",
            "enabled": True,
            "sessionKey": "websocket:c1",
            "lastRunAtMs": None,
            "createdAtMs": 1,
            "updatedAtMs": 1,
        }
    )
    assert trigger_null.last_run_at_ms is None


def test_local_trigger_from_dict_accepts_null_run_history() -> None:
    """Null runHistory must load as empty, matching CronJobState.from_store_dict."""
    trigger = LocalTrigger.from_dict(
        {
            "id": "t1",
            "name": "n",
            "enabled": True,
            "channel": "websocket",
            "chatId": "c1",
            "sessionKey": "websocket:c1",
            "runHistory": None,
            "createdAtMs": 1,
            "updatedAtMs": 1,
        }
    )
    assert trigger.run_history == []


# --- stranded pages: recovery must not need a restart (ticket #17) -------------
#
# 2026-11-30. `recover_processing_deliveries()` runs only at gateway start, so a
# page abandoned inside a live process was invisible until the next restart.
# `Restart=on-failure` rescues a crash, not a delivery that failed while the
# gateway stayed up. The runner now re-reads processing/ whenever it has nothing
# left to claim — the one moment nothing can be in flight.

def _strand(store: LocalTriggerStore, trigger: LocalTrigger, content: str, status: str | None):
    """Enqueue, claim (which moves the page into processing/), then stamp a status."""
    store.enqueue(trigger.id, content)
    claimed = store.claim_deliveries()
    assert len(claimed) == 1
    assert claimed[0].path is not None and claimed[0].path.parent.name == "processing"
    if status is not None:
        store.write_delivery_run_record(claimed[0], status=status)
    return claimed[0]


def _abandon_in_processing(store: LocalTriggerStore, trigger: LocalTrigger, delivery_id: str, status: str):
    """Put a page directly into processing/, as a task that died mid-delivery leaves it.

    Written after the runner has started, because the start-only recovery would
    otherwise pick it up and the test would prove nothing about the idle tick.
    """
    path = store.processing_dir / f"1796000000000-{delivery_id}.json"
    _write_delivery_file(path, trigger_id=trigger.id, delivery_id=delivery_id)
    (store.runs_dir / f"{delivery_id}.json").write_text(
        json.dumps({"delivery_id": delivery_id, "status": status}), encoding="utf-8"
    )
    return path


async def test_idle_tick_requeues_a_stranded_delivery_without_a_restart(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="CI review",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    submitted: list[InboundMessage] = []

    async def _submit_turn(msg: InboundMessage):
        submitted.append(msg)
        return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id, content="done")

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=_submit_turn,
            is_channel_enabled=_channel_is_enabled,
            poll_interval_s=0.01,
        )
    )
    try:
        await asyncio.sleep(0.05)  # startup recovery has run; the loop is idle
        abandoned = _abandon_in_processing(store, trigger, "tdl_stranded", "processing")
        assert abandoned.exists()
        for _ in range(300):
            if submitted:
                break
            await asyncio.sleep(0.01)
        assert submitted, "the idle tick never picked up the stranded page"
        assert submitted[0].content == "queued"
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    assert list(store.processing_dir.glob("*.json")) == []
    assert store.claim_deliveries() == []


async def test_idle_tick_never_reruns_a_finished_delivery(tmp_path: Path) -> None:
    """A page whose turn already ran must be left alone: re-delivery would run it twice."""
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="Fold",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    submitted: list[InboundMessage] = []

    async def _submit_turn(msg: InboundMessage):
        submitted.append(msg)
        return None

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=_submit_turn,
            is_channel_enabled=_channel_is_enabled,
            poll_interval_s=0.01,
        )
    )
    try:
        await asyncio.sleep(0.05)
        finished = _abandon_in_processing(store, trigger, "tdl_finished", "ok")
        await asyncio.sleep(0.2)
        assert submitted == [], "a finished delivery was delivered a second time"
        assert store.requeue_stranded_deliveries() == 0
        assert finished.exists(), "the finished page must stay where a human can see it"
        assert (store.runs_dir / "tdl_finished.json").exists()
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def test_a_raising_turn_is_retried_and_not_stranded(tmp_path: Path) -> None:
    """Ticket #17's stated mechanism: pin what actually happens. It is a retry."""
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="CI review",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    delivery = store.enqueue(trigger.id, "Review failed CI")
    raised = asyncio.Event()

    async def _submit_turn(_msg: InboundMessage):
        raised.set()
        raise RuntimeError("model call failed")

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=_submit_turn,
            is_channel_enabled=_channel_is_enabled,
            poll_interval_s=0.01,
        )
    )
    try:
        await asyncio.wait_for(raised.wait(), timeout=1)
        for _ in range(100):
            if not list(store.processing_dir.glob("*.json")):
                break
            await asyncio.sleep(0.01)
        assert list(store.processing_dir.glob("*.json")) == [], (
            "a raising turn left its page stranded in processing"
        )
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    # Never stranded: the page is out of processing and either back in the inbox
    # for a retry or exhausted into failed/ — both are decisions, not a loss.
    assert list(store.processing_dir.glob("*.json")) == []
    inbox = [p for p in store.inbox_dir.glob("*.json") if delivery.id in p.name]
    failed = [p for p in store.failed_dir.glob("*.json") if delivery.id in p.name]
    assert len(inbox) + len(failed) == 1, "the raising delivery vanished from the store"
    surviving = inbox or failed
    payload = json.loads(surviving[0].read_text(encoding="utf-8"))
    body = payload.get("delivery", payload)
    assert body["attempts"] >= 1
    assert "model call failed" in (body.get("lastError") or "")


def test_startup_recovery_leaves_a_finished_page_alone(tmp_path: Path) -> None:
    """The start-only recovery must not re-run a delivery whose turn already ran."""
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="Fold",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    finished = _strand(store, trigger, "It's time for the fold.", "ok")

    restarted = LocalTriggerStore(tmp_path)
    assert restarted.recover_processing_deliveries() == 0
    assert [p.name for p in restarted.processing_dir.glob("*.json")] == [finished.path.name]


@pytest.mark.asyncio
async def test_a_long_turn_in_one_session_does_not_block_another(tmp_path: Path) -> None:
    """#163 acceptance 1: a long turn in A must not hold B, and an arrival that
    lands *during* A's turn must still be claimed and run."""
    store = LocalTriggerStore(tmp_path)
    slow = store.create(name="slow", channel="websocket", chat_id="a", session_key="websocket:a")
    fast = store.create(name="fast", channel="websocket", chat_id="b", session_key="websocket:b")
    store.enqueue(slow.id, "slow")
    store.enqueue(fast.id, "fast")

    loop = asyncio.get_running_loop()
    marks: dict[str, float] = {}

    async def _submit_turn(msg: InboundMessage):
        marks[f"{msg.content}:start"] = loop.time()
        if msg.content == "slow":
            await asyncio.sleep(0.5)
        marks[f"{msg.content}:end"] = loop.time()
        return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id, content="ok")

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=_submit_turn,
            is_channel_enabled=_channel_is_enabled,
            poll_interval_s=0.01,
        )
    )
    try:
        for _ in range(400):
            if "fast:end" in marks:
                break
            await asyncio.sleep(0.01)
        assert "fast:end" in marks, "the fast session never ran"
        assert "slow:end" not in marks, "the fast session waited behind the slow one"

        late = store.create(name="late", channel="websocket", chat_id="c", session_key="websocket:c")
        store.enqueue(late.id, "late")
        for _ in range(400):
            if "late:end" in marks:
                break
            await asyncio.sleep(0.01)
        assert "late:end" in marks, "a delivery enqueued during a running turn was never claimed"
        assert "slow:end" not in marks, "the late arrival also waited for the slow turn"
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    # The ordering assertions are the ones inside the try: by the time the fast
    # and late deliveries finished, the slow turn had still not closed. Nothing is
    # asserted after the cancel, because cancelling the runner is what ends the
    # slow turn — an assertion here would be reading the teardown, not the run.


@pytest.mark.asyncio
async def test_two_deliveries_for_one_session_never_overlap_and_keep_order(tmp_path: Path) -> None:
    """#163 acceptance 2: same session stays serial and ordered, and its
    after-delivery chain runs inside that serialization."""
    store = LocalTriggerStore(tmp_path)
    trig = store.create(name="one session", channel="websocket", chat_id="s", session_key="websocket:s")
    store.enqueue(trig.id, "first")
    store.enqueue(trig.id, "second")

    loop = asyncio.get_running_loop()
    order: list[str] = []
    spans: dict[str, tuple[float, float]] = {}

    async def _submit_turn(msg: InboundMessage):
        started = loop.time()
        order.append(msg.content)
        await asyncio.sleep(0.15)
        spans[msg.content] = (started, loop.time())
        return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id, content="ok")

    async def _after(_store, _trigger, _delivery, _response, _submit):
        order.append("after")

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=_submit_turn,
            is_channel_enabled=_channel_is_enabled,
            after_delivery_ok=_after,
            poll_interval_s=0.01,
        )
    )
    try:
        for _ in range(400):
            if len(spans) == 2:
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    assert order == ["first", "after", "second", "after"], order
    assert spans["second"][0] >= spans["first"][1], "two deliveries for one session overlapped"


# --- a task that outlives its turn (#163 rejection, 2026-12-10) ---------------
#
# A fold page's turn closes, then the after-delivery chain (fold -> day -> tidy)
# keeps the task alive behind it. At the 05:47 restart the shutdown cancelled
# exactly that task, the page was re-queued, and noya folded a second time at
# 05:48:56. The turn had already run: the page must complete, not be retried.

@pytest.mark.asyncio
async def test_a_delivery_cancelled_after_its_turn_finished_is_not_re_queued(
    tmp_path: Path,
) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="fold",
        channel="websocket",
        chat_id="chat-1",
        session_key="websocket:chat-1",
        sender_id="daily-compaction",
    )
    delivery = store.enqueue(trigger.id, "It's time for the fold.")

    hang = asyncio.Event()

    async def submit_turn(msg: InboundMessage) -> OutboundMessage:
        return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id, content="Folded.")

    async def after_delivery_ok(*_args, **_kwargs) -> None:
        await hang.wait()  # the day chain, still running when the gateway stops

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=submit_turn,
            is_channel_enabled=_channel_is_enabled,
            after_delivery_ok=after_delivery_ok,
            poll_interval_s=0.01,
        )
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    try:
        while loop.time() < deadline:
            if _read_run_record(store, delivery.id).get("status") == "ok":
                break
            await asyncio.sleep(0.01)
        assert _read_run_record(store, delivery.id)["status"] == "ok"
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    record = _read_run_record(store, delivery.id)
    assert record["status"] == "ok"        # the turn's outcome is not overwritten
    assert record["attempts"] == 0         # the page was NOT re-queued
    assert store.claim_deliveries() == []  # nothing left to run


# --- the cancellation record names the Deal stage (#1030, desk ruling) --------

async def _cancel_after_ok(store: LocalTriggerStore, trigger, delivery, *, deal_stage_for):
    hang = asyncio.Event()

    async def submit_turn(msg: InboundMessage) -> OutboundMessage:
        return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id, content="Folded.")

    async def after_delivery_ok(*_args, **_kwargs) -> None:
        await hang.wait()  # the day chain, still running when the gateway stops

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=submit_turn,
            is_channel_enabled=_channel_is_enabled,
            after_delivery_ok=after_delivery_ok,
            deal_stage_for=deal_stage_for,
            poll_interval_s=0.01,
        )
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    try:
        while loop.time() < deadline:
            if _read_run_record(store, delivery.id).get("status") == "ok":
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_a_cancelled_chain_records_the_deal_stage_it_was_cut_at(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="fold", channel="websocket", chat_id="chat-1",
        session_key="websocket:chat-1", sender_id="daily-compaction",
    )
    delivery = store.enqueue(trigger.id, "It's time for the fold.")

    await _cancel_after_ok(
        store, trigger, delivery,
        deal_stage_for=lambda key: {"stage": "day-open", "day_submitted": True},
    )

    record = _read_run_record(store, delivery.id)
    assert record["status"] == "ok"          # the turn's outcome is not overwritten
    assert record["deal_stage"] == "day-open"  # joined here, not inferred
    assert isinstance(record["deal_stage_at_ms"], int)


@pytest.mark.asyncio
async def test_an_unreadable_stage_is_recorded_as_unknown_not_as_silence(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="fold", channel="websocket", chat_id="chat-1",
        session_key="websocket:chat-1", sender_id="daily-compaction",
    )
    delivery = store.enqueue(trigger.id, "It's time for the fold.")

    def _boom(_key: str):
        raise RuntimeError("session store unavailable")

    await _cancel_after_ok(store, trigger, delivery, deal_stage_for=_boom)

    record = _read_run_record(store, delivery.id)
    assert record["deal_stage"] == "unknown"


def test_the_recorded_deal_stage_survives_a_later_write(tmp_path: Path) -> None:
    # A re-dispatched page rewrites its record; the stage a chain was cut at is a
    # fact about the delivery and must not be erased by that write.
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="fold", channel="websocket", chat_id="chat-1",
        session_key="websocket:chat-1", sender_id="daily-compaction",
    )
    delivery = store.enqueue(trigger.id, "x")
    store.write_delivery_run_record(delivery, trigger=trigger, status="ok",
                                    extra={"deal_stage": "day-open", "deal_stage_at_ms": 1})
    store.write_delivery_run_record(delivery, trigger=trigger, status="ok", response="again")
    assert _read_run_record(store, delivery.id)["deal_stage"] == "day-open"


# --- #16's remaining case: claimed-waiting vs abandoned, in one fixture --------
#
# The desk's fixture (2026-12-05): one genuinely stranded page, one legitimately
# claimed-waiting page, and a non-empty inbox, each delivered exactly once. With
# the concurrent dispatcher (#163) the "waiting its turn" state is common and can
# last a long time, so the distinction matters more than it did when the sweep
# was idle-only. The guard is structural: the sweep runs only when nothing is in
# flight. This row pins that, and it fails if the gate is removed.

@pytest.mark.asyncio
async def test_a_stranded_page_is_not_requeued_while_a_delivery_is_in_flight(
    tmp_path: Path,
) -> None:
    store = LocalTriggerStore(tmp_path)
    slow = store.create(
        name="slow", channel="websocket", chat_id="c1", session_key="websocket:slow"
    )
    other = store.create(
        name="other", channel="websocket", chat_id="c2", session_key="websocket:other"
    )
    store.enqueue(slow.id, "slow turn")

    started = asyncio.Event()
    release = asyncio.Event()

    async def submit_turn(msg: InboundMessage) -> OutboundMessage:
        if msg.content == "slow turn":
            started.set()
            await release.wait()
        return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id, content="done")

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store,
            submit_turn=submit_turn,
            is_channel_enabled=_channel_is_enabled,
            poll_interval_s=0.01,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        # A page abandoned by a dead task appears WHILE another delivery is in
        # flight, and a second page keeps the inbox non-empty.
        abandoned = _abandon_in_processing(store, other, "tdl_abandoned_16", "queued")
        store.enqueue(other.id, "inbox page")
        for _ in range(20):          # several loop iterations with inflight non-empty
            await asyncio.sleep(0.01)
        assert abandoned.exists(), "a page was pulled out of processing while a turn was live"
        record = _read_run_record(store, "tdl_abandoned_16")
        assert record.get("attempts") in (None, 0)
        assert "requeued" not in (record.get("last_error") or "")
    finally:
        release.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def test_the_sweep_leaves_a_page_it_was_told_is_in_flight(tmp_path: Path) -> None:
    # The other half of the same distinction, at the predicate: an id passed in
    # ``exclude`` is held by the live runner and must not be requeued even if the
    # sweep is called directly.
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="fold", channel="websocket", chat_id="c1", session_key="websocket:c1"
    )
    held = _strand(store, trigger, "held by the runner", status="queued")

    assert store.requeue_stranded_deliveries(exclude={held.id}) == 0
    assert held.path is not None and held.path.exists()

    # and without the exclusion it is the stranded page the sweep exists for
    assert store.requeue_stranded_deliveries() == 1


# --- ownership artifact (#1042): publish, never decide ------------------------

@pytest.mark.asyncio
async def test_the_runner_publishes_the_ids_it_holds(tmp_path: Path) -> None:
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="slow", channel="websocket", chat_id="c1", session_key="websocket:slow"
    )
    delivery = store.enqueue(trigger.id, "slow turn")

    started = asyncio.Event()
    release = asyncio.Event()

    async def submit_turn(msg: InboundMessage) -> OutboundMessage:
        started.set()
        await release.wait()
        return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id, content="done")

    task = asyncio.create_task(
        run_local_trigger_queue(
            store=store, submit_turn=submit_turn,
            is_channel_enabled=_channel_is_enabled, poll_interval_s=0.01,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        published = store.read_runner_owner()
        assert published is not None
        assert published["pid"] == os.getpid()
        assert delivery.id in published["inflight"]
        assert published["closed"] is False
    finally:
        release.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def test_the_artifact_is_not_an_input_the_sweep_still_requeues_a_stranded_page(
    tmp_path: Path,
) -> None:
    # A stale artifact naming a page is EVIDENCE, never permission. The sweep does
    # not read the artifact at all, so a dead owner cannot suppress a real rescue.
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="fold", channel="websocket", chat_id="c1", session_key="websocket:c1"
    )
    stranded = _strand(store, trigger, "abandoned by a dead task", status="queued")
    store.write_runner_owner({
        "version": 1, "pid": 999999, "started_at_ms": 1,
        "updated_at_ms": 3_000_000_000_000, "inflight": [stranded.id], "closed": False,
    })

    assert store.requeue_stranded_deliveries() == 1
    assert not (stranded.path and stranded.path.exists())


_TOOL = Path(__file__).resolve().parents[3] / "workspace" / "bin" / "trigger-claims.py"


def _start_token(pid: int) -> int:
    with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
        return int(f.read().rsplit(")", 1)[1].split()[19])


@pytest.mark.skipif(not _TOOL.exists(), reason="observers live in the workspace checkout")
def test_the_observer_reports_held_not_held_stale_and_unknown(tmp_path: Path) -> None:
    import subprocess
    import sys
    import time as _time

    store = LocalTriggerStore(tmp_path)
    trigger = store.create(
        name="fold", channel="websocket", chat_id="c1", session_key="websocket:c1"
    )
    page = _strand(store, trigger, "claimed, not started", status="queued")
    env = {**os.environ, "TRIGGERS_DIR": str(tmp_path / "triggers")}
    now = int(_time.time() * 1000)
    good_token = _start_token(os.getpid())

    def publish(**overrides) -> None:
        payload = {
            "version": 1, "pid": os.getpid(), "pid_start_ticks": good_token,
            "started_at_ms": now, "updated_at_ms": now,
            "inflight": [str(page.id)], "closed": False,
        }
        payload.update(overrides)
        store.write_runner_owner(payload)

    def run() -> dict:
        out = subprocess.run(
            [sys.executable, str(_TOOL), "--json"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        return json.loads(out.stdout)

    # 1. HELD — and the no-write control: updated_at_ms an hour old changes nothing.
    publish(updated_at_ms=now - 3_600_000)
    held = run()
    assert held["runner_owner"]["state"] == "HELD", held["runner_owner"]
    assert held["processing"][0]["verdict"] == "HELD"

    # 2. a VERIFIED publisher that does not list it — absence means something
    publish(inflight=[])
    absent = run()
    assert absent["processing"][0]["verdict"] == "NOT-HELD"

    # 3. pid-reuse control: the pid is alive but its start token is not the one
    #    recorded, so the listed id is STALE, not HELD.
    publish(pid_start_ticks=1)
    reused = run()
    assert reused["runner_owner"]["state"] == "STALE", reused["runner_owner"]
    assert "start token" in reused["runner_owner"]["reason"]
    assert reused["processing"][0]["verdict"] == "STALE"

    # 4. absent under an UNVERIFIED publisher — absence proves nothing
    publish(pid_start_ticks=1, inflight=[])
    unknown = run()
    assert unknown["processing"][0]["verdict"] == "UNKNOWN"

    # 5. an unreadable artifact is UNKNOWN, never "not held"
    store.owner_path.write_text("not json at all", encoding="utf-8")
    broken = run()
    assert broken["runner_owner"]["state"] == "UNKNOWN"
    assert broken["processing"][0]["verdict"] == "UNKNOWN"

    # 6. no artifact at all is the same honest answer
    store.owner_path.unlink()
    none = run()
    assert none["runner_owner"]["reason"] == "no artifact"
    assert none["processing"][0]["verdict"] == "UNKNOWN"


def test_a_failed_first_attempt_names_its_cause_and_says_it_never_requeued(tmp_path: Path) -> None:
    """#1088, 2026-12-11. `error` is the final outcome; `last_error` is the
    attempt path. A row that failed on its first attempt carries the cause AND
    an explicit null, so a reader can tell "never re-queued" from "not recorded"
    — the six rows of the 05:00 batch that said neither."""
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(name="t", channel="websocket", chat_id="c", session_key="websocket:c")
    delivery = store.enqueue(trigger.id, "page")

    store.write_delivery_run_record(
        delivery, trigger=trigger, status="error", error="trigger not found"
    )

    record = _read_run_record(store, delivery.id)
    assert record["error"] == "trigger not found"
    assert "last_error" in record
    assert record["last_error"] is None


def test_an_error_status_with_no_text_names_the_status(tmp_path: Path) -> None:
    """A failed row with no supplied text must still name a reason; a null
    `error` on a failed row reads as "no cause" (#1088)."""
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(name="t", channel="websocket", chat_id="c", session_key="websocket:c")
    delivery = store.enqueue(trigger.id, "page")

    store.write_delivery_run_record(delivery, trigger=trigger, status="stale-skipped")

    record = _read_run_record(store, delivery.id)
    assert record["error"] == "stale-skipped"


def test_a_requeued_delivery_keeps_both_texts(tmp_path: Path) -> None:
    """The two fields can differ and both are true: `last_error` is what the
    re-queue wrote, `error` is how the final attempt ended."""
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(name="t", channel="websocket", chat_id="c", session_key="websocket:c")
    delivery = store.enqueue(trigger.id, "page")

    assert store.retry_delivery(delivery, "transient: channel closed") is True
    store.write_delivery_run_record(
        delivery, trigger=trigger, status="error", error="final: provider died"
    )

    record = _read_run_record(store, delivery.id)
    assert record["error"] == "final: provider died"
    assert record["last_error"] == "transient: channel closed"
    assert record["attempts"] == 1


def test_attempt_error_is_the_correct_name_for_last_error(tmp_path: Path) -> None:
    """#1091: `last_error` is an attempt text, not an error. Both keys are
    written with the same value so a reader that reads either gets the same
    story; `last_error` is the deprecated alias until a release has passed."""
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(name="t", channel="websocket", chat_id="c", session_key="websocket:c")
    delivery = store.enqueue(trigger.id, "page")

    assert store.retry_delivery(delivery, "transient: channel closed") is True
    store.write_delivery_run_record(delivery, trigger=trigger, status="error", error="final")

    record = _read_run_record(store, delivery.id)
    assert record["attempt_error"] == "transient: channel closed"
    assert record["last_error"] == record["attempt_error"]


def test_a_first_attempt_failure_says_never_requeued_in_the_new_key_too(tmp_path: Path) -> None:
    """`attempt_error: null` is a value — "never re-queued" — on the row that
    would otherwise say nothing (#1088/#1091)."""
    store = LocalTriggerStore(tmp_path)
    trigger = store.create(name="t", channel="websocket", chat_id="c", session_key="websocket:c")
    delivery = store.enqueue(trigger.id, "page")

    store.write_delivery_run_record(delivery, trigger=trigger, status="error", error="boom")

    record = _read_run_record(store, delivery.id)
    assert record["attempt_error"] is None
    assert record["last_error"] is None
