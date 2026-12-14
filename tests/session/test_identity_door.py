"""The pod-side door client for the identity census — ticket #1190.

The pod holds no census copy. When `NANOBOT_IDENTITY_CENSUS_DOOR` is set the
allocator reserves a candidate by POSTing to the canonical reservation door
(POST /identity/reserve on TheMachine's wake door) instead of reading a local
file. The door wraps `identity_census.reserve_checked()` under the same flock
the native allocator uses, so native and pod reservations are one queue.

Any failure — door down, wrong key, 503, an answer without `reserved` — leaves
the session UNNAMED. There is no local fallback.
"""
from __future__ import annotations

import json
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from nanobot.session import identity_census as ic
from nanobot.session import session_handles as sh
from nanobot.session.manager import SessionManager
from nanobot.session.session_handles import SESSION_HANDLE_METADATA_KEY, SessionHandleResolver

KEY = "test-door-key-0123456789"


def _make_server(census_path: Path, *, key: str = KEY, state: dict | None = None):
    state = state if state is not None else {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            if self.path.rstrip("/") != "/identity/reserve":
                self.send_response(404)
                self.end_headers()
                return
            if self.headers.get("X-Door-Key") != key:
                return self._json(401, {"ok": False, "error": "wrong or missing X-Door-Key"})
            if state.get("blind"):
                return self._json(200, {"something": "else"})
            if state.get("fail503"):
                return self._json(503, {"ok": False, "error": "identity census unavailable: " + state["fail503"]})
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
            try:
                result = ic.reserve_checked(census_path, req.get("name"), req.get("session_key"),
                                            source="allocator", shore=req.get("shore"))
            except ic.CensusUnavailable as exc:
                return self._json(503, {"ok": False, "error": "identity census unavailable: %s" % exc})
            return self._json(200, result)

        def _json(self, code, payload):
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d/identity/reserve" % srv.server_address[1]


def _census(tmp_path: Path, names: dict | None = None, revision: int = 1) -> Path:
    path = tmp_path / "census.json"
    path.write_text(json.dumps({"version": 1, "revision": revision, "names": names or {}}),
                    encoding="utf-8")
    return path


@pytest.fixture
def door(tmp_path, monkeypatch):
    census = _census(tmp_path)
    keyfile = tmp_path / "door.key"
    keyfile.write_text(KEY, encoding="utf-8")
    srv, url = _make_server(census)
    monkeypatch.setenv(sh.IDENTITY_DOOR_ENV, url)
    monkeypatch.setenv(sh.IDENTITY_DOOR_KEY_ENV, str(keyfile))
    yield census, url, srv
    srv.shutdown()
    srv.server_close()


def _name_for(manager: SessionManager, key: str) -> str | None:
    h = SessionHandleResolver(manager).handle_for_session(key)
    return h.name if h else None


def test_the_pod_allocates_through_the_door_and_holds_no_local_census(tmp_path, door):
    census, url, _ = door
    manager = SessionManager(tmp_path)
    local_census = ic.census_path(manager.sessions_dir)
    # the test rig seeds an EMPTY local census; the door path must not use it
    before = local_census.read_text() if local_census.exists() else None

    manager.save(manager.get_or_create("websocket:pod-new"))
    name = _name_for(manager, "websocket:pod-new")

    assert name is not None
    doc = json.loads(census.read_text())
    assert doc["names"][name]["session_key"] == "websocket:pod-new"
    assert doc["names"][name]["shore"] == "pod"
    assert doc["revision"] == 2                # one bump for one reservation
    # the local census (empty seed) was not touched: the pod holds no local copy
    assert (local_census.read_text() if local_census.exists() else None) == before


def test_a_held_name_through_the_door_is_skipped_and_the_next_candidate_taken(tmp_path, door):
    census, url, _ = door
    census.write_text(json.dumps({"version": 1, "revision": 3, "names": {
        "kevu": {"state": "current", "shore": "pod"},
        "peti": {"state": "current", "shore": "both"},
    }}), encoding="utf-8")
    manager = SessionManager(tmp_path)
    manager.save(manager.get_or_create("websocket:walk"))
    name = _name_for(manager, "websocket:walk")
    assert name is not None and name not in {"kevu", "peti"}


def test_door_unreachable_leaves_the_session_unnamed(tmp_path, monkeypatch):
    keyfile = tmp_path / "door.key"
    keyfile.write_text(KEY, encoding="utf-8")
    monkeypatch.setenv(sh.IDENTITY_DOOR_ENV, "http://127.0.0.1:1/identity/reserve")
    monkeypatch.setenv(sh.IDENTITY_DOOR_KEY_ENV, str(keyfile))
    manager = SessionManager(tmp_path)
    manager.save(manager.get_or_create("websocket:down"))
    assert _name_for(manager, "websocket:down") is None
    meta = manager.read_session_metadata("websocket:down")
    assert meta is not None
    assert not (meta.get("metadata") or {}).get(SESSION_HANDLE_METADATA_KEY)


def test_a_wrong_key_leaves_the_session_unnamed(tmp_path, monkeypatch):
    census = _census(tmp_path)
    keyfile = tmp_path / "door.key"
    keyfile.write_text("not-the-key", encoding="utf-8")
    srv, url = _make_server(census)
    try:
        monkeypatch.setenv(sh.IDENTITY_DOOR_ENV, url)
        monkeypatch.setenv(sh.IDENTITY_DOOR_KEY_ENV, str(keyfile))
        manager = SessionManager(tmp_path)
        manager.save(manager.get_or_create("websocket:wrongkey"))
        assert _name_for(manager, "websocket:wrongkey") is None
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_door_503_leaves_the_session_unnamed(tmp_path, monkeypatch):
    census = _census(tmp_path)
    keyfile = tmp_path / "door.key"
    keyfile.write_text(KEY, encoding="utf-8")
    srv, url = _make_server(census, state={"fail503": "no census"})
    try:
        monkeypatch.setenv(sh.IDENTITY_DOOR_ENV, url)
        monkeypatch.setenv(sh.IDENTITY_DOOR_KEY_ENV, str(keyfile))
        manager = SessionManager(tmp_path)
        manager.save(manager.get_or_create("websocket:five03"))
        assert _name_for(manager, "websocket:five03") is None
    finally:
        srv.shutdown()
        srv.server_close()


def test_an_answer_without_reserved_leaves_the_session_unnamed(tmp_path, monkeypatch):
    census = _census(tmp_path)
    keyfile = tmp_path / "door.key"
    keyfile.write_text(KEY, encoding="utf-8")
    srv, url = _make_server(census, state={"blind": True})
    try:
        monkeypatch.setenv(sh.IDENTITY_DOOR_ENV, url)
        monkeypatch.setenv(sh.IDENTITY_DOOR_KEY_ENV, str(keyfile))
        manager = SessionManager(tmp_path)
        manager.save(manager.get_or_create("websocket:blind"))
        assert _name_for(manager, "websocket:blind") is None
    finally:
        srv.shutdown()
        srv.server_close()


def test_cross_shore_concurrency_one_name_one_winner(tmp_path):
    """Native local reservation + pod HTTP reservation race for one name (#1190).

    Eight callers — four native (direct `reserve_checked` on the census file)
    and four pod (HTTP to the door) — attempt the SAME name at once. Exactly one
    reservation is created and the revision is bumped exactly once; every
    caller is answered with the winner's entry.
    """
    census = _census(tmp_path)
    keyfile = tmp_path / "door.key"
    keyfile.write_text(KEY, encoding="utf-8")
    srv, url = _make_server(census)
    try:
        def native(i):
            return ic.reserve_checked(census, "race", "websocket:native-%d" % i)

        def pod(i):
            req = urllib.request.Request(
                url, method="POST",
                data=json.dumps({"name": "race", "session_key": "websocket:pod-%d" % i, "shore": "pod"}).encode(),
            )
            req.add_header("Content-Type", "application/json")
            req.add_header("X-Door-Key", KEY)
            with urllib.request.urlopen(req, timeout=5) as r:
                return json.loads(r.read())

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(native, i) for i in range(4)] + [pool.submit(pod, i) for i in range(4)]
            results = [f.result() for f in futures]

        created = [r for r in results if r.get("created") is True]
        assert len(created) == 1
        winner = created[0]["entry"]["session_key"]
        assert all(r["entry"]["session_key"] == winner for r in results)
        doc = json.loads(census.read_text())
        assert doc["revision"] == 2           # one bump for the one winner
        assert doc["names"]["race"]["session_key"] == winner
    finally:
        srv.shutdown()
        srv.server_close()
