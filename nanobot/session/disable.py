"""Durable per-session disable — the lever #144's quiesce did not have (#146).

WHY THIS EXISTS. On 2026-12-07 the desk asked for a resident to be quiesced before a pod
took over its work. The harness's closest control, `/api/webui/stop-session`, published an
ordinary `/stop`: it cancelled the turn in flight and drained the queue, and then a
`wake-lark` trigger opened a NEW turn nineteen minutes later. `stop-session` is a
turn-cancel wearing a state's name. This module is the state.

WHY A FILE AND NOT A FIELD ON THE SESSION RECORD. The obvious home for the flag is
`session.metadata`, which the store persists and reloads — and it is the wrong home while a
gateway is running: `SessionManager._cached()` (manager.py:1706) is a plain OrderedDict
with no mtime validation, so a flag written into the session file by an operator tool is
INVISIBLE to the live process until that key is evicted. A refusal that only takes effect
after a restart is not a refusal. So the state is a marker file, stat'ed at admission:

    <runtime data dir>/session-disabled/<urlsafe-b64(session_key)>   (0600, JSON body)

It is durable (a file survives a restart by definition), immediate (one `exists()` per
turn, no cache to invalidate), and it never touches the session record — so `enable`
removes the marker and the record is exactly as it was.

THE REFUSAL IS NOT A DELETION. Nothing here removes a session, a baton, a history line or
a workspace file. A disabled session is refused; it is not erased, and enabling restores
the same record without reconstruction.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

from nanobot.config.paths import get_runtime_subdir


def _dir() -> Path:
    return get_runtime_subdir("session-disabled")


def marker_path(session_key: str) -> Path:
    """The marker for one session key. base64url so a key can never escape the directory."""
    name = base64.urlsafe_b64encode(session_key.encode("utf-8")).decode("ascii").rstrip("=")
    return _dir() / name


def read_flag(session_key: str) -> dict[str, Any] | None:
    """The stored flag, or None when the session is not disabled.

    A marker that exists but cannot be parsed still counts as DISABLED: the fail-closed
    direction is the only safe one for a control whose whole purpose is to stop a turn.
    """
    path = marker_path(session_key)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return {"unreadable": True}
    try:
        data = json.loads(raw)
    except ValueError:
        return {"unreadable": True}
    return data if isinstance(data, dict) else {"unreadable": True}


def is_disabled(session_key: str) -> bool:
    """The admission check. One stat in the common case; no cache, no session load."""
    return marker_path(session_key).exists()


def disable(session_key: str, *, by: str | None = None, reason: str | None = None,
            at: str | None = None) -> dict[str, Any]:
    """Write the marker and return what is now on disk (read back, never assumed)."""
    import datetime as _dt

    path = marker_path(session_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "session_key": session_key,
        "disabled": True,
        "at": at or _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "by": by,
        "reason": reason,
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return read_flag(session_key) or {}


def enable(session_key: str) -> bool:
    """Remove the marker. Returns True when a marker was actually there."""
    path = marker_path(session_key)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def disabled_keys() -> list[str]:
    """Every session currently disabled, for an operator who wants the whole picture."""
    out: list[str] = []
    for p in sorted(_dir().glob("*")):
        if p.suffix == ".tmp":
            continue
        try:
            raw = base64.urlsafe_b64decode(p.name + "=" * (-len(p.name) % 4)).decode("utf-8")
        except Exception:
            continue
        out.append(raw)
    return out
