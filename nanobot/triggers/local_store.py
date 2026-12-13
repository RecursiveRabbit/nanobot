"""Workspace-scoped local trigger store and delivery queue."""

from __future__ import annotations

import errno
import json
import os
import secrets
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

from filelock import FileLock
from loguru import logger

from nanobot.triggers.local_types import LocalTrigger, TriggerDelivery, TriggerRunRecord
from nanobot.utils.helpers import truncate_text
from nanobot.utils.run_records import (
    safe_run_record_name,
    write_run_record as write_automation_run_record,
)

_TRIGGER_ID_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_MAX_RUN_HISTORY = 20
_MAX_DELIVERY_ATTEMPTS = 10
_RUN_RECORD_TEXT_MAX_CHARS = 4000
_PROCESSING_RECOVERY_ERROR = "delivery was recovered from interrupted processing"
_PROCESSING_STRANDED_ERROR = "delivery was requeued from processing while the runner was idle"


class TriggerStoreError(RuntimeError):
    """Base class for trigger store errors."""


class TriggerNotFoundError(TriggerStoreError):
    """Raised when a trigger ID does not exist."""


class TriggerDisabledError(TriggerStoreError):
    """Raised when a trigger is disabled."""


class LocalTriggerStore:
    """Persistent local triggers for one workspace."""

    # #1087: how many reads before a store is called corrupt, and how long to wait
    # between them. Bounded on purpose — 3 reads over ~100 ms costs a reader a
    # tenth of a second; calling it corrupt on the first read costs every trigger.
    _LOAD_ATTEMPTS = 3
    _LOAD_RETRY_SLEEP_S = 0.05

    def __init__(self, workspace_path: Path):
        self.workspace_path = Path(workspace_path)
        self.root = self.workspace_path / "triggers"
        self.store_path = self.root / "triggers.json"
        self.inbox_dir = self.root / "inbox"
        self.processing_dir = self.root / "processing"
        self._warned_stranded: set[str] = set()
        self.failed_dir = self.root / "failed"
        self.runs_dir = self.root / "runs"
        self.owner_path = self.root / "runner-owner.json"
        self._lock = FileLock(str(self.root / ".lock"))

    def write_runner_owner(self, payload: dict[str, Any]) -> Path:
        """Publish which deliveries the live runner currently holds (#1042).

        A publication, not an input: nothing in the delivery path reads this
        file, and a stale copy is evidence for a human, never permission to
        requeue anything. Atomic write (tmp + rename), so a reader never sees a
        half-written list.
        """
        self.root.mkdir(parents=True, exist_ok=True)
        self._atomic_write(self.owner_path, json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return self.owner_path

    def read_runner_owner(self) -> dict[str, Any] | None:
        """The last published ownership record, or None when none was written."""
        try:
            data = json.loads(self.owner_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def create(
        self,
        *,
        name: str,
        channel: str,
        chat_id: str,
        session_key: str,
        sender_id: str = "trigger",
        origin_metadata: dict[str, Any] | None = None,
    ) -> LocalTrigger:
        """Create a new session-bound local trigger."""
        clean_name = _clean_name(name)
        channel = channel.strip()
        chat_id = chat_id.strip()
        session_key = session_key.strip()
        if not channel or not chat_id or not session_key:
            raise ValueError("channel, chat_id, and session_key are required")

        now = _now_ms()
        self._ensure_dirs()
        with self._lock:
            triggers = self._load_triggers_unlocked()
            existing_ids = {trigger.id for trigger in triggers}
            trigger_id = _new_trigger_id(existing_ids)
            trigger = LocalTrigger(
                id=trigger_id,
                name=clean_name,
                enabled=True,
                channel=channel,
                chat_id=chat_id,
                session_key=session_key,
                sender_id=sender_id.strip() or "trigger",
                origin_metadata=dict(origin_metadata or {}),
                created_at_ms=now,
                updated_at_ms=now,
            )
            triggers.append(trigger)
            self._save_triggers_unlocked(triggers)
            return trigger

    def list_triggers(self, *, include_disabled: bool = False) -> list[LocalTrigger]:
        """List triggers in this workspace."""
        self._ensure_dirs()
        with self._lock:
            triggers = self._load_triggers_unlocked()
        if not include_disabled:
            triggers = [trigger for trigger in triggers if trigger.enabled]
        return sorted(triggers, key=lambda trigger: (trigger.updated_at_ms, trigger.id), reverse=True)

    def list_for_session(
        self,
        session_key: str,
        *,
        include_disabled: bool = True,
    ) -> list[LocalTrigger]:
        """List triggers bound to one session key."""
        return [
            trigger
            for trigger in self.list_triggers(include_disabled=include_disabled)
            if trigger.session_key == session_key
        ]

    def get(self, trigger_id: str) -> LocalTrigger | None:
        """Return one trigger by ID."""
        self._ensure_dirs()
        with self._lock:
            return self._find_unlocked(self._load_triggers_unlocked(), trigger_id)

    def enable(self, trigger_id: str, *, enabled: bool) -> LocalTrigger | None:
        """Enable or disable a trigger."""
        self._ensure_dirs()
        with self._lock:
            triggers = self._load_triggers_unlocked()
            trigger = self._find_unlocked(triggers, trigger_id)
            if trigger is None:
                return None
            trigger.enabled = enabled
            trigger.updated_at_ms = _now_ms()
            self._save_triggers_unlocked(triggers)
            return trigger

    def update(self, trigger_id: str, *, name: str | None = None) -> LocalTrigger | None:
        """Update mutable trigger fields."""
        self._ensure_dirs()
        with self._lock:
            triggers = self._load_triggers_unlocked()
            trigger = self._find_unlocked(triggers, trigger_id)
            if trigger is None:
                return None
            if name is not None:
                trigger.name = _clean_name(name)
            trigger.updated_at_ms = _now_ms()
            self._save_triggers_unlocked(triggers)
            return trigger

    def delete(self, trigger_id: str) -> bool:
        """Delete a trigger by ID."""
        trigger_id = trigger_id.strip()
        self._ensure_dirs()
        with self._lock:
            triggers = self._load_triggers_unlocked()
            remaining = [trigger for trigger in triggers if trigger.id != trigger_id]
            if len(remaining) == len(triggers):
                return False
            self._save_triggers_unlocked(remaining)
            self._delete_delivery_files_for_trigger_unlocked(trigger_id)
            return True

    def enqueue(self, trigger_id: str, content: str) -> TriggerDelivery:
        """Queue a delivery for the gateway process to consume."""
        trigger_id = trigger_id.strip()
        if not content.strip():
            raise ValueError("trigger message is required")
        self._ensure_dirs()
        with self._lock:
            triggers = self._load_triggers_unlocked()
            trigger = self._find_unlocked(triggers, trigger_id)
            if trigger is None:
                raise TriggerNotFoundError(f"trigger not found: {trigger_id}")
            if not trigger.enabled:
                raise TriggerDisabledError(f"trigger is disabled: {trigger_id}")
            delivery = TriggerDelivery(
                id=f"tdl_{uuid.uuid4().hex[:12]}",
                trigger_id=trigger_id,
                content=content,
                created_at_ms=_now_ms(),
            )
            path = self.inbox_dir / f"{delivery.created_at_ms}-{delivery.id}.json"
            self._atomic_write(path, json.dumps(_delivery_payload(delivery), ensure_ascii=False))
            delivery.path = path
            run_record_path: Path | None = None
            try:
                run_record_path = self.write_delivery_run_record(
                    delivery,
                    trigger=trigger,
                    status="queued",
                )
                trigger.last_message = _run_record_text(content)
                trigger.updated_at_ms = delivery.created_at_ms
                self._save_triggers_unlocked(triggers)
            except BaseException:
                path.unlink(missing_ok=True)
                if run_record_path is not None:
                    run_record_path.unlink(missing_ok=True)
                delivery.path = None
                raise
            return delivery

    def claim_deliveries(self, *, limit: int = 20) -> list[TriggerDelivery]:
        """Move pending deliveries into processing and return them."""
        self._ensure_dirs()
        claimed: list[TriggerDelivery] = []
        with self._lock:
            for path in sorted(self.inbox_dir.glob("*.json"))[: max(0, limit)]:
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    delivery = TriggerDelivery.from_dict(
                        data.get("delivery", data),
                        path=self.processing_dir / path.name,
                    )
                except Exception:
                    logger.exception("Trigger: failed to parse delivery {}", path)
                    self._move_bad_delivery_unlocked(path)
                    continue
                os.replace(path, cast(Path, delivery.path))
                claimed.append(delivery)
        return claimed

    def recover_processing_deliveries(self) -> int:
        """Requeue deliveries left in processing by an interrupted gateway."""
        self._ensure_dirs()
        recovered = 0
        with self._lock:
            for path in sorted(self.processing_dir.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    delivery = TriggerDelivery.from_dict(
                        data.get("delivery", data),
                        path=path,
                    )
                except Exception:
                    logger.exception("Trigger: failed to parse processing delivery {}", path)
                    self._move_bad_delivery_unlocked(path)
                    continue
                if self._run_record_status(delivery) in ("ok", "error"):
                    # The turn already ran; only the delete was lost. Re-running
                    # it on the next start would deliver a finished turn twice,
                    # and a double fold is destructive in a way a late page is not.
                    logger.warning(
                        "Trigger: delivery {} finished before the last stop but its page "
                        "survived; leaving it for a human rather than re-running it",
                        delivery.id,
                    )
                    continue
                if self._retry_delivery_unlocked(delivery, _PROCESSING_RECOVERY_ERROR):
                    recovered += 1
        return recovered

    def run_record_status(self, delivery: TriggerDelivery) -> str | None:
        """The delivery's run-record status, or None when there is no record."""
        return self._run_record_status(delivery)

    def _run_record_status(self, delivery: TriggerDelivery) -> str | None:
        """Read the delivery's run-record status, or None when there is no record."""
        record_path = self.runs_dir / f"{delivery.id}.json"
        with suppress(OSError, ValueError):
            record = json.loads(record_path.read_text(encoding="utf-8"))
            if isinstance(record, dict):
                value = record.get("status")
                return value if isinstance(value, str) else None
        return None

    def requeue_stranded_deliveries(self, *, exclude: set[str] | None = None) -> int:
        """Requeue processing pages whose run record shows no finished delivery.

        The runner calls this between batches, when nothing is in flight. A page
        still in processing/ at that moment cannot be running, so it was
        abandoned: its handler raised and the recovery move failed, its
        completion step was interrupted, or the task that owned it died.
        Recovering at start only cannot see any of those while the process stays
        up, and `Restart=on-failure` only helps a crash — not a delivery that
        failed inside a live gateway.

        Pages whose run record says ok/error are LEFT ALONE ON PURPOSE: the turn
        already ran, and delivering it again would run it twice. A double fold is
        destructive in a way a late page is not, so those pages are a human's to
        clear and bin/trigger-claims.py names them LEAK.

        ``exclude`` names deliveries that are IN FLIGHT right now. The runner calls
        this only when no task is running, but a page can sit in processing/ with no
        run record yet — claimed, task not started, record not written — and this
        sweep reads that as abandoned. With concurrency (#163) the window is wide
        enough to matter, so the caller passes the ids it holds.
        """
        self._ensure_dirs()
        requeued = 0
        with self._lock:
            for path in sorted(self.processing_dir.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    delivery = TriggerDelivery.from_dict(
                        data.get("delivery", data),
                        path=path,
                    )
                except Exception:
                    logger.exception("Trigger: failed to parse stranded delivery {}", path)
                    self._move_bad_delivery_unlocked(path)
                    continue
                status = self._run_record_status(delivery)
                if exclude and delivery.id in exclude:
                    # Claimed, or running, under a task this runner still owns.
                    continue
                if status in ("ok", "error"):
                    if delivery.id not in self._warned_stranded:
                        self._warned_stranded.add(delivery.id)
                        logger.warning(
                            "Trigger: delivery {} finished ({}) but its page is still claimed; "
                            "leaving it for a human — re-delivering a finished turn is worse",
                            delivery.id,
                            status,
                        )
                    continue
                if self._retry_delivery_unlocked(delivery, _PROCESSING_STRANDED_ERROR):
                    requeued += 1
        return requeued

    def complete_delivery(self, delivery: TriggerDelivery) -> None:
        """Delete a claimed delivery after it is handled."""
        if delivery.path is None:
            return
        self._ensure_dirs()
        with self._lock:
            delivery.path.unlink(missing_ok=True)

    def retry_delivery(self, delivery: TriggerDelivery, error: str) -> bool:
        """Retry a claimed delivery unless it exceeded the attempt limit."""
        if delivery.path is None:
            return False
        self._ensure_dirs()
        with self._lock:
            return self._retry_delivery_unlocked(delivery, error)

    def record_delivery(
        self,
        trigger_id: str,
        *,
        status: str,
        error: str | None = None,
        run_at_ms: int | None = None,
    ) -> None:
        """Record the latest delivery status on a trigger."""
        self._ensure_dirs()
        run_at_ms = run_at_ms or _now_ms()
        with self._lock:
            triggers = self._load_triggers_unlocked()
            trigger = self._find_unlocked(triggers, trigger_id)
            if trigger is None:
                return
            trigger.last_run_at_ms = run_at_ms
            trigger.last_status = "ok" if status == "ok" else "error"
            trigger.last_error = None if status == "ok" else (error or "delivery failed")
            trigger.updated_at_ms = _now_ms()
            trigger.run_history.append(
                TriggerRunRecord(
                    run_at_ms=run_at_ms,
                    status=trigger.last_status,
                    error=trigger.last_error,
                )
            )
            trigger.run_history = trigger.run_history[-_MAX_RUN_HISTORY:]
            self._save_triggers_unlocked(triggers)

    def write_run_record(self, run_id: str, record: dict[str, Any]) -> Path:
        """Write an internal audit record for one local trigger delivery."""
        self._ensure_dirs()
        return write_automation_run_record(self.runs_dir, run_id, record)

    def write_delivery_run_record(
        self,
        delivery: TriggerDelivery,
        *,
        status: str,
        trigger: LocalTrigger | None = None,
        error: str | None = None,
        response: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> Path:
        """Write the durable audit record for one local trigger delivery.

        The clocks in this record are NOT interchangeable (#1022, 2026-12-10):

        - ``created_at_ms``: when the page was minted — the decision/queue time.
        - ``dispatched_at_ms``: the FIRST hand-off to ``submit_turn``, written on
          the first ``processing`` write and carried forward by every later
          write. The recipient's session starts its turn at that moment, so a
          single published "wake lag" is ``created_at_ms -> dispatched_at_ms``.
        - ``updated_at_ms``: when this record was last written. On ``ok`` or
          ``error`` it is the close of the turn; on ``processing`` it is that
          write; on ``queued`` it is the enqueue itself. Read as a claim or an
          attempt time, a ``queued`` record reports a 0.0 s lag for a page
          nobody has started.
        - ``dispatches``: how many times the page was handed to
          ``submit_turn``. ``dispatches == 1`` is the exactly-once claim a
          reader can check.
        - ``attempts``: how many times the page was RE-QUEUED after a failure or
          a stranded requeue — the retry counter and its ceiling — never the
          count of dispatches.

        The TWO error fields are not interchangeable either (#1088, 2026-12-11):

        - ``error``: the outcome of the FINAL attempt — why this page ended as it
          did. Written on every non-ok terminal status; when the caller supplies
          no text the status itself is written, so a failed row can never read
          as "no cause".
        - ``last_error``: the text stored on the delivery when it was last
          RE-QUEUED (the attempt path). The key is always present; ``null``
          means the delivery was never re-queued — never "not recorded".
          **Deprecated alias of ``attempt_error``** (#1091): same value, both
          keys written, until the readers have moved.
        """
        if trigger is None:
            trigger = self.get(delivery.trigger_id)
        record = _delivery_run_record(delivery, trigger)
        record["status"] = status
        if error:
            record["error"] = _run_record_text(error)
        elif status not in ("ok", "queued", "processing"):
            # No text supplied: the status IS the classification. A null here
            # would read as "no cause" on a row that failed (#1088).
            record["error"] = status
        if response is not None:
            record["response"] = _run_record_text(response)
        if extra:
            record.update(extra)
        record.update(self._delivery_run_clock(delivery.id, status))
        return self.write_run_record(delivery.id, record)

    def _delivery_run_clock(self, delivery_id: str, status: str) -> dict[str, int]:
        """Carry the dispatch stamp forward, and count one dispatch per processing write.

        ``write_run_record`` replaces the record on every write, so the stamp has
        to be read back and carried or the ``ok`` write would erase the moment the
        page was handed over. Nothing is invented: a page that never reached
        ``processing`` has no dispatch fields at all.
        """
        prior: dict[str, Any] = {}
        path = self.runs_dir / f"{safe_run_record_name(delivery_id)}.json"
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prior = loaded
        except (OSError, ValueError):
            prior = {}
        dispatches = int(prior.get("dispatches") or 0)
        dispatched_at_ms = prior.get("dispatched_at_ms")
        if status == "processing":
            dispatches += 1
            if dispatched_at_ms is None:
                dispatched_at_ms = _now_ms()
        clock: dict[str, int] = {}
        if dispatched_at_ms is not None:
            clock["dispatched_at_ms"] = int(dispatched_at_ms)
        if dispatches:
            clock["dispatches"] = dispatches
        # The Deal stage a chain was cut at is a fact about the delivery, not
        # about this write: carry it forward so a re-dispatch cannot erase it.
        for sticky in ("deal_stage", "deal_stage_at_ms"):
            if sticky in prior and sticky not in clock:
                clock[sticky] = prior[sticky]
        return clock

    def _ensure_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.processing_dir.mkdir(parents=True, exist_ok=True)
        self.failed_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def _load_triggers_unlocked(self) -> list[LocalTrigger]:
        if not self.store_path.exists():
            return []
        # A FIRST parse failure is not evidence of corruption (#1087). The sweep
        # writes with temp+os.replace (4a2ccc6), but an older writer truncated in
        # place and any reader can still land inside a replace it does not share
        # atomicity with. On 2026-12-11 05:00:01 one such read lost every trigger
        # (43 -> 0) and the loader called it corruption on the first try.
        # Retry a few times, a few tens of milliseconds apart, and SAY which
        # attempt won. Only when every read fails is the file moved aside.
        last_exc: Exception | None = None
        for attempt in range(1, self._LOAD_ATTEMPTS + 1):
            try:
                data = json.loads(self.store_path.read_text(encoding="utf-8"))
                store_data = cast(dict[str, Any], data)
                raw_triggers = cast(list[Any], store_data.get("triggers", []))
                triggers = [
                    LocalTrigger.from_dict(cast(dict[str, Any], raw))
                    for raw in raw_triggers
                    if isinstance(raw, dict)
                ]
                if attempt > 1:
                    logger.warning(
                        "Trigger store: loaded on attempt {}/{} after {} failed read(s) — "
                        "the first read was not corruption",
                        attempt,
                        self._LOAD_ATTEMPTS,
                        attempt - 1,
                    )
                return triggers
            except Exception as exc:  # noqa: BLE001 — any read/parse failure is retried
                last_exc = exc
                if attempt < self._LOAD_ATTEMPTS:
                    time.sleep(self._LOAD_RETRY_SLEEP_S)
        backup = self.store_path.with_suffix(
            self.store_path.suffix + f".corrupt-{int(time.time())}"
        )
        with suppress(OSError):
            os.replace(self.store_path, backup)
        raise TriggerStoreError(
            f"trigger store at {self.store_path} could not be loaded after "
            f"{self._LOAD_ATTEMPTS} reads and was preserved as a .corrupt-<ts> backup"
        ) from last_exc

    def _save_triggers_unlocked(self, triggers: list[LocalTrigger]) -> None:
        payload = {
            "version": 1,
            "triggers": [trigger.to_dict() for trigger in triggers],
        }
        self._atomic_write(self.store_path, json.dumps(payload, indent=2, ensure_ascii=False))

    @staticmethod
    def _find_unlocked(
        triggers: list[LocalTrigger],
        trigger_id: str,
    ) -> LocalTrigger | None:
        return next((trigger for trigger in triggers if trigger.id == trigger_id), None)

    def _move_bad_delivery_unlocked(self, path: Path) -> None:
        target = self.failed_dir / f"{path.name}.bad"
        with suppress(OSError):
            os.replace(path, target)

    def _retry_delivery_unlocked(self, delivery: TriggerDelivery, error: str) -> bool:
        if delivery.path is None:
            return False
        if delivery.attempts + 1 >= _MAX_DELIVERY_ATTEMPTS:
            delivery.attempts += 1
            delivery.last_error = error
            failed = self.failed_dir / delivery.path.name
            self._atomic_write(failed, json.dumps(_delivery_payload(delivery), ensure_ascii=False))
            delivery.path.unlink(missing_ok=True)
            return False
        delivery.attempts += 1
        delivery.last_error = error
        target = self.inbox_dir / delivery.path.name
        self._atomic_write(target, json.dumps(_delivery_payload(delivery), ensure_ascii=False))
        delivery.path.unlink(missing_ok=True)
        return True

    def _delete_delivery_files_for_trigger_unlocked(self, trigger_id: str) -> None:
        for directory in (self.inbox_dir, self.processing_dir, self.failed_dir):
            for path in directory.iterdir():
                if not path.is_file():
                    continue
                if self._delivery_file_trigger_id(path) != trigger_id:
                    continue
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning(
                        "Trigger: failed to delete delivery file {} for deleted trigger {}: {}",
                        path,
                        trigger_id,
                        exc,
                    )

    @staticmethod
    def _delivery_file_trigger_id(path: Path) -> str | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        payload = cast(dict[str, Any], data) if isinstance(data, dict) else None
        raw = payload.get("delivery", payload) if payload is not None else None
        if not isinstance(raw, dict):
            return None
        delivery_data = cast(dict[str, Any], raw)
        trigger_id = delivery_data.get("triggerId", delivery_data.get("trigger_id", ""))
        return str(trigger_id) if trigger_id else None

    @staticmethod
    def _atomic_write(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
            with suppress(PermissionError):
                fd = os.open(str(path.parent), os.O_RDONLY)
                try:
                    try:
                        os.fsync(fd)
                    except OSError as exc:
                        if exc.errno != errno.EINVAL:
                            raise
                finally:
                    os.close(fd)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise


def _new_trigger_id(existing_ids: set[str]) -> str:
    for _ in range(100):
        suffix = "".join(secrets.choice(_TRIGGER_ID_ALPHABET) for _ in range(8))
        candidate = f"trg_{suffix}"
        if candidate not in existing_ids:
            return candidate
    raise TriggerStoreError("could not allocate a unique trigger id")


def _clean_name(name: str) -> str:
    stripped = " ".join(name.strip().split())
    return (stripped or "Local trigger")[:120]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _delivery_payload(delivery: TriggerDelivery) -> dict[str, Any]:
    return {
        "version": 1,
        "delivery": delivery.to_dict(),
    }


def _delivery_run_record(
    delivery: TriggerDelivery,
    trigger: LocalTrigger | None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "kind": "local_trigger",
        "trigger_id": delivery.trigger_id,
        "delivery_id": delivery.id,
        "content": _run_record_text(delivery.content),
        "created_at_ms": delivery.created_at_ms,
        "attempts": delivery.attempts,
    }
    # Both error keys are always present so that "no prior attempt" is a value
    # and never an absence (#1088, 2026-12-11: seven rows that failed together
    # carried `error: "trigger not found"` and `last_error: null`, and nothing
    # in the record said the second meant "never re-queued").
    #
    # `attempt_error` is the correct name for what `last_error` holds (#1091):
    # the text stored when the page was last RE-QUEUED. Both keys are written,
    # same value, until the readers have moved; `last_error` is the deprecated
    # alias and is removed only after a release.
    record["last_error"] = (
        _run_record_text(delivery.last_error) if delivery.last_error else None
    )
    record["attempt_error"] = record["last_error"]
    if trigger is not None:
        record.update(
            {
                "trigger_name": trigger.name,
                "session_key": trigger.session_key,
                "channel": trigger.channel,
                "chat_id": trigger.chat_id,
                "sender_id": trigger.sender_id,
                "origin_metadata": trigger.origin_metadata,
            }
        )
    return record


def _run_record_text(value: str) -> str:
    return truncate_text(value, _RUN_RECORD_TEXT_MAX_CHARS)
