"""#1087: one bad read of the trigger store must not cost every trigger.

Measured 2026-12-11 05:00:01 — a reader caught the store mid-write, the loader
called it corrupt on the FIRST parse failure and moved 43 triggers aside; the
store was then empty (43 -> 0) and every page that named a trigger failed with
`trigger not found`.

The loader now retries a bounded number of times, says which attempt won, and
only preserves-and-raises when every read fails.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nanobot.triggers.local_store import LocalTriggerStore, TriggerStoreError


class _FlakyPath:
    """First read hands back a truncated file; later reads hand back the whole one.

    This is the shape of 05:00:01 in one object: the bytes were not corrupt, the
    reader was early.
    """

    def __init__(self, real: Path) -> None:
        self._real = real
        self.reads = 0

    def exists(self) -> bool:  # noqa: D401 — Path API
        return True

    def read_text(self, encoding: str = "utf-8") -> str:
        self.reads += 1
        whole = self._real.read_text(encoding=encoding)
        return whole[: len(whole) // 2] if self.reads == 1 else whole

    def with_suffix(self, suffix: str) -> Path:
        return self._real.with_suffix(suffix)

    @property
    def suffix(self) -> str:
        # The failure path builds `<store>.corrupt-<ts>` from this; without it a
        # regression surfaces as AttributeError instead of the honest error.
        return self._real.suffix

    def __fspath__(self) -> str:
        # os.replace(store_path, backup) needs a path-like on the failure path.
        return str(self._real)


def _store_with_one_trigger(tmp_path: Path) -> LocalTriggerStore:
    store = LocalTriggerStore(tmp_path)
    store.create(name="wake-pore", channel="websocket", chat_id="pore", session_key="websocket:pore")
    return store


def test_a_transient_bad_read_is_retried_and_never_called_corruption(tmp_path, monkeypatch):
    store = _store_with_one_trigger(tmp_path)
    monkeypatch.setattr(LocalTriggerStore, "_LOAD_RETRY_SLEEP_S", 0)

    flaky = _FlakyPath(store.store_path)
    store.store_path = flaky  # type: ignore[assignment]

    triggers = store.list_triggers()

    assert [t.name for t in triggers] == ["wake-pore"]
    assert flaky.reads == 2, "the loader must re-read before declaring corruption"
    assert not list(tmp_path.glob("triggers/triggers.json.corrupt-*")), (
        "a read that recovers must not preserve the store aside"
    )


def test_a_store_that_never_parses_is_still_preserved_and_says_how_many_reads(
    tmp_path, monkeypatch
):
    store = _store_with_one_trigger(tmp_path)
    monkeypatch.setattr(LocalTriggerStore, "_LOAD_RETRY_SLEEP_S", 0)
    store.store_path.write_text('{"version": 1, "triggers": [', encoding="utf-8")

    with pytest.raises(TriggerStoreError) as excinfo:
        store.list_triggers()

    message = str(excinfo.value)
    assert "3 reads" in message, message
    backups = list(tmp_path.glob("triggers/triggers.json.corrupt-*"))
    assert len(backups) == 1, backups
    assert backups[0].read_text(encoding="utf-8").startswith('{"version"')
