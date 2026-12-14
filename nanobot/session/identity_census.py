"""The canonical identity census and its reservation door (ticket #1190).

One file is the record of every name this house has used, holds, or has
reserved — on either shore. A new handle is RESERVED there BEFORE it is written
into session metadata, and the read fails closed: no census, no allocation; a
session may remain unnamed rather than be given a name nobody checked.

Why this exists: on 2026-12-14 the allocator minted `kevu` for a 512-byte webui
recovery shell because the native store had never held that name — the name was
live on the pod shore (Studi's reporter). The generator is deterministic and the
candidate walk starts at `kevu`; only a current-and-historical census on both
shores can refuse it. Names compare case-folded.

The file (default: <sessions_dir>/../identity-census.json):

    {"version": 1,
     "revision": <int, bumped on every write>,
     "updated_at": <iso>,
     "sources": {...},
     "names": {"<casefolded name>": {"state": "current"|"historical"|"reserved",
                                      "shore": "native"|"pod"|"both"|"...",
                                      "session_key": ..., "at": ...}}}
"""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

ENV_CENSUS = "NANOBOT_IDENTITY_CENSUS"
CENSUS_FILENAME = "identity-census.json"


class CensusUnavailable(RuntimeError):
    """The census could not be read; allocation must not proceed."""


def census_path(sessions_dir: Path | None = None) -> Path:
    """Where the census lives: env override, else beside the sessions root."""
    env = os.environ.get(ENV_CENSUS)
    if env:
        return Path(env)
    if sessions_dir is not None:
        return Path(sessions_dir).parent / CENSUS_FILENAME
    return Path.home() / ".nanobot" / CENSUS_FILENAME


def normalize(name: Any) -> str:
    return str(name).strip().removeprefix("@").casefold()


def load(path: Path) -> dict[str, Any]:
    """Read the census, or raise CensusUnavailable (never a silent empty set)."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise CensusUnavailable(f"no identity census at {path}") from e
    except (OSError, ValueError) as e:
        raise CensusUnavailable(f"identity census unreadable at {path}: {e}") from e
    if not isinstance(raw, dict) or not isinstance(raw.get("names"), dict):
        raise CensusUnavailable(f"identity census at {path} carries no names map")
    return raw


def held_names(census: dict[str, Any]) -> set[str]:
    return {normalize(n) for n in census.get("names", {})}


def holds(census: dict[str, Any], name: Any) -> bool:
    """Any state counts: current, historical, reserved — a name is a name."""
    return normalize(name) in held_names(census)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def reserve_checked(
    path: Path,
    name: str,
    session_key: str | None = None,
    *,
    source: str = "allocator",
    state: str = "reserved",
    shore: str | None = None,
) -> dict[str, Any]:
    """The canonical reservation, with the door contract (#1190).

    Returns:
      {"reserved": True,  "created": True,  "revision": n, "entry": {...}}
          this call inserted the name and bumped the revision;
      {"reserved": True,  "created": False, "revision": n, "entry": {...}}
          the same session_key already holds it — an idempotent retry, no bump;
      {"reserved": False, "created": False, "revision": n, "entry": {...}}
          another bearer holds the name; entry/revision are the held record.

    CensusUnavailable propagates: a caller must not fall back to a local guess.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lock = p.with_name(p.name + ".lock")
    with lock.open("a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            census = load(p)
            key = normalize(name)
            revision = int(census.get("revision") or 0)
            entry = census["names"].get(key)
            if entry is not None:
                same = bool(session_key) and entry.get("session_key") == session_key
                return {
                    "reserved": same,
                    "created": False,
                    "revision": revision,
                    "entry": entry,
                }
            entry = {
                "state": state,
                "shore": shore,
                "source": source,
                "session_key": session_key,
                "at": _now(),
            }
            census["names"][key] = entry
            census["revision"] = revision + 1
            census["updated_at"] = _now()
            _atomic_write(p, census)
            return {
                "reserved": True,
                "created": True,
                "revision": census["revision"],
                "entry": entry,
            }
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _atomic_write(p: Path, doc: dict[str, Any]) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def reserve(
    path: Path,
    name: str,
    *,
    session_key: str | None = None,
    source: str = "allocator",
    state: str = "reserved",
    shore: str | None = None,
) -> bool:
    """Bool form used by the allocator: True = this call created the reservation."""
    return reserve_checked(
        path, name, session_key, source=source, state=state, shore=shore
    )["created"]


def write_snapshot(path: Path, names: dict[str, dict[str, Any]], *,
                   sources: dict[str, Any] | None = None,
                   extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Write a whole census snapshot (builder use). Bumps revision atomically."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lock = p.with_name(p.name + ".lock")
    with lock.open("a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            try:
                old = load(p)
            except CensusUnavailable:
                old = {}
            doc = {
                "version": 1,
                "revision": int(old.get("revision") or 0) + 1,
                "updated_at": _now(),
                "sources": sources or {},
                "names": {normalize(k): v for k, v in names.items()},
            }
            if extra:
                doc.update(extra)
            fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(doc, fh, indent=1, sort_keys=True)
                    fh.write("\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, p)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return doc
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
