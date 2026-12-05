"""The last inch of the duplicate-fold guard (#16, 2026-12-05).

The retry beat will not mint a second fold page while one is on file, and it holds
a queued page the session has already folded past. This predicate catches the
remaining case: a page that was already CLAIMED when the goodnight landed. Those
live in the gateway, so they get their own rows rather than riding the runner's
stubbed-predicate tests.

Five cases, and the two middle ones are the pair that makes it a measurement:
a page older than the goodnight is stale, a page newer than it is not.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from nanobot.cli.gateway_runtime import _fold_page_is_stale, _goodnight_epoch_ms

GOODNIGHT = datetime(2026, 12, 5, 9, 0, 0)


class _SessionManager:
    def __init__(self, metadata: dict | None) -> None:
        self._metadata = metadata

    def read_session_metadata(self, _key: str) -> dict | None:
        return self._metadata


class _Trigger:
    def __init__(self, *, sender_id: str = "daily-compaction",
                 session_key: str | None = "websocket:x") -> None:
        self.sender_id = sender_id
        self.session_key = session_key


class _Delivery:
    def __init__(self, created_at_ms: int) -> None:
        self.created_at_ms = created_at_ms


def _at(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def test_a_page_minted_before_the_goodnight_is_stale() -> None:
    sm = _SessionManager({"_last_goodnight": GOODNIGHT.isoformat()})
    page = _Delivery(_at(GOODNIGHT - timedelta(hours=1)))
    assert _fold_page_is_stale(sm, _Trigger(), page) is True


def test_a_page_minted_after_the_goodnight_is_not_stale() -> None:
    sm = _SessionManager({"_last_goodnight": GOODNIGHT.isoformat()})
    page = _Delivery(_at(GOODNIGHT + timedelta(minutes=1)))
    assert _fold_page_is_stale(sm, _Trigger(), page) is False


@pytest.mark.parametrize("metadata", [None, {}, {"_last_goodnight": ""},
                                      {"_last_goodnight": "not-a-date"}])
def test_an_unreadable_or_absent_goodnight_never_makes_a_page_stale(metadata) -> None:
    # A miss must be False: a session we cannot read must never cause a skip.
    assert _fold_page_is_stale(_SessionManager(metadata), _Trigger(), _Delivery(1)) is False


def test_a_non_fold_page_is_never_stale() -> None:
    # A wake or notify page is not made stale by a fold. Only the beat's pages are.
    sm = _SessionManager({"_last_goodnight": GOODNIGHT.isoformat()})
    page = _Delivery(_at(GOODNIGHT - timedelta(hours=1)))
    assert _fold_page_is_stale(sm, _Trigger(sender_id="trigger"), page) is False


def test_goodnight_epoch_reads_naive_and_offset_stamps_alike() -> None:
    naive = _goodnight_epoch_ms("2026-12-05T09:00:00")
    offset = _goodnight_epoch_ms("2026-12-05T09:00:00-05:00")
    assert naive == offset
    assert _goodnight_epoch_ms(None) == 0
    assert _goodnight_epoch_ms("") == 0
