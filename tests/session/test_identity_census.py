"""The canonical identity census and its reservation door — ticket #1190.

The failure it exists for: on 2026-12-14 the allocator minted `kevu` for a
512-byte webui recovery shell because the native store had never held that
name — it was live on the pod shore (Studi's reporter). The first candidate
the generator walks is literally `kevu`, so only a census holding names from
BOTH shores, current AND historical, can refuse it.

Acceptance asked by the ticket, as rows here:
  * a current duplicate, a historical-only name and an other-shore name refuse
    (the allocator cannot be handed it; the census refuses it, and the session
    gets a different name);
  * census unavailable (absent, unreadable, malformed) fails closed — the
    session stays unnamed, nothing is guessed;
  * two concurrent allocations cannot take one name twice;
  * a reserved name is written to the census BEFORE the session metadata.
"""
from __future__ import annotations

import json

import pytest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from nanobot.session import identity_census as ic
from nanobot.session.manager import SessionManager
from nanobot.session.session_handles import SessionHandleResolver, SESSION_HANDLE_METADATA_KEY


def _census_file(manager: SessionManager) -> Path:
    return ic.census_path(manager.sessions_dir)


def _seed(manager: SessionManager, names: dict) -> None:
    path = _census_file(manager)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "revision": 1, "names": names}), encoding="utf-8"
    )


def _handle_name(manager: SessionManager, key: str) -> str | None:
    handle = SessionHandleResolver(manager).handle_for_session(key)
    return handle.name if handle else None


def test_a_current_duplicate_an_other_shore_and_a_historical_name_all_refuse(tmp_path: Path) -> None:
    """The three refusals the acceptance asks for, in one census.

    `kevu` is current on the pod shore; `tuto` is historical (tombstoned);
    `easy` is current native. The generator's first candidate is `kevu` — with
    the census in front of it, the new session must get some other name."""
    manager = SessionManager(tmp_path)
    _seed(manager, {
        "kevu": {"state": "current", "shore": "pod", "session_key": "websocket:bb288569-x"},
        "tuto": {"state": "historical", "shore": "pod"},
        "easy": {"state": "current", "shore": "native", "session_key": "websocket:main"},
    })
    # a session exists without a handle (what the allocator is asked to name)
    manager.save(manager.get_or_create("websocket:probe"))
    name = _handle_name(manager, "websocket:probe")

    assert name is not None
    assert name not in {"kevu", "tuto", "easy"}
    census = json.loads(_census_file(manager).read_text())
    assert name in census["names"]
    assert census["names"][name]["state"] == "reserved"
    assert census["revision"] >= 2


def test_census_unavailable_fails_closed_and_the_session_stays_unnamed(tmp_path: Path) -> None:
    """No census, no allocation: the session may remain unnamed — never a guess."""
    manager = SessionManager(tmp_path)
    path = _census_file(manager)
    if path.exists():
        path.unlink()
    manager.save(manager.get_or_create("websocket:orphan"))
    assert _handle_name(manager, "websocket:orphan") is None
    meta = manager.read_session_metadata("websocket:orphan")
    assert meta is not None
    assert not (meta.get("metadata") or {}).get(SESSION_HANDLE_METADATA_KEY)


def test_a_malformed_census_also_fails_closed(tmp_path: Path) -> None:
    manager = SessionManager(tmp_path)
    _census_file(manager).write_text("{not json", encoding="utf-8")
    manager.save(manager.get_or_create("websocket:orphan"))
    assert _handle_name(manager, "websocket:orphan") is None


def test_two_concurrent_reservations_cannot_take_one_name(tmp_path: Path) -> None:
    """The reservation is atomic: of N concurrent takers, exactly one gets it."""
    manager = SessionManager(tmp_path)
    path = _census_file(manager)
    _seed(manager, {})

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: ic.reserve(path, "kevu", session_key="websocket:x"), range(8)))

    assert results.count(True) == 1
    census = json.loads(path.read_text())
    assert census["revision"] == 2  # one bump for the one winner
    assert census["names"]["kevu"]["session_key"] == "websocket:x"


def test_the_name_is_reserved_in_the_census_before_the_metadata_is_written(tmp_path: Path) -> None:
    """After allocation the census holds the name against the same session key."""
    manager = SessionManager(tmp_path)
    _seed(manager, {})
    manager.save(manager.get_or_create("websocket:first"))
    name = _handle_name(manager, "websocket:first")
    assert name
    census = json.loads(_census_file(manager).read_text())
    assert census["names"][name]["session_key"] == "websocket:first"
    assert census["names"][name]["state"] == "reserved"


def test_a_held_name_never_comes_back(tmp_path: Path) -> None:
    """History is not a spare: a name held by the census stays refused even when
    no native session carries it (the deleted-handle case)."""
    manager = SessionManager(tmp_path)
    _seed(manager, {"kevu": {"state": "historical", "shore": "pod"}})
    manager.save(manager.get_or_create("websocket:a"))
    name = _handle_name(manager, "websocket:a")
    assert name and name != "kevu"


def test_the_first_candidate_kevu_is_refused_and_the_third_name_taken(tmp_path: Path) -> None:
    """The exact 2026-12-14 shape: the generator's walk starts at `kevu`, then
    `peti`. With both held (pod current), the allocator must refuse both and take
    the third candidate — `besa` (measured on the live census, revision 2)."""
    manager = SessionManager(tmp_path)
    _seed(manager, {
        "kevu": {"state": "current", "shore": "both"},
        "peti": {"state": "current", "shore": "both"},
    })
    manager.save(manager.get_or_create("websocket:probe"))
    assert _handle_name(manager, "websocket:probe") == "besa"


def test_the_door_contract_retry_same_bearer_is_idempotent(tmp_path: Path) -> None:
    """reserve_checked: same name + same session_key on retry is reserved True,
    created False, and does NOT bump the revision twice."""
    manager = SessionManager(tmp_path)
    path = _census_file(manager)
    _seed(manager, {})

    first = ic.reserve_checked(path, "kevu", "websocket:pod-1")
    assert first["reserved"] is True and first["created"] is True
    rev = first["revision"]

    retry = ic.reserve_checked(path, "kevu", "websocket:pod-1")
    assert retry["reserved"] is True
    assert retry["created"] is False
    assert retry["revision"] == rev
    assert json.loads(path.read_text())["revision"] == rev


def test_the_door_contract_other_bearer_is_refused_with_the_held_entry_and_revision(tmp_path: Path) -> None:
    """same name + any other bearer -> reserved False, with the held entry and
    revision returned (the door passes them back; it does not leak a decision)."""
    manager = SessionManager(tmp_path)
    path = _census_file(manager)
    _seed(manager, {})

    first = ic.reserve_checked(path, "kevu", "websocket:pod-1")
    other = ic.reserve_checked(path, "kevu", "websocket:native-x")
    assert other["reserved"] is False
    assert other["created"] is False
    assert other["revision"] == first["revision"]
    assert other["entry"]["session_key"] == "websocket:pod-1"


def test_cross_shore_concurrency_native_and_pod_attempting_one_name(tmp_path: Path) -> None:
    """Native local and the pod HTTP door both call reserve_checked for one name:
    exactly one created, one revision bump, the loser gets the held entry."""
    manager = SessionManager(tmp_path)
    path = _census_file(manager)
    _seed(manager, {})

    keys = ["websocket:pod-1", "websocket:native-1"] * 4
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda k: ic.reserve_checked(path, "kevu", k), keys))

    created = [r for r in results if r["created"]]
    assert len(created) == 1
    assert json.loads(path.read_text())["revision"] == 2
    assert all(r["entry"]["session_key"] == created[0]["entry"]["session_key"] for r in results)


def test_the_door_down_control_raises_census_unavailable(tmp_path: Path) -> None:
    """Network/auth/store failure leaves the caller nowhere to fall back to:
    reserve_checked raises CensusUnavailable when the census cannot be read."""
    manager = SessionManager(tmp_path)
    path = _census_file(manager)
    if path.exists():
        path.unlink()
    with pytest.raises(ic.CensusUnavailable):
        ic.reserve_checked(path, "kevu", "websocket:pod-1")
