"""Short, pronounceable public handles for persisted sessions."""

from __future__ import annotations

import hashlib
import logging
import math
import re
import secrets
from dataclasses import dataclass
from typing import Any, Iterator, TypedDict, cast

from nanobot.session import identity_census
from nanobot.session.manager import SessionManager

logger = logging.getLogger(__name__)

SESSION_HANDLE_METADATA_KEY = "session_handle"
_DELIVERY_ONLY_METADATA_KEY = "_delivery_only"
#: #1190: when a shore has no local census it reserves names through the canonical
#: door instead (POST /identity/reserve on the TheMachine wake door). Absent env =
#: the local census path, unchanged.
IDENTITY_DOOR_ENV = "NANOBOT_IDENTITY_CENSUS_DOOR"
IDENTITY_DOOR_KEY_ENV = "NANOBOT_IDENTITY_CENSUS_DOOR_KEY_FILE"
IDENTITY_DOOR_TIMEOUT_S = 5.0

_MAX_SESSION_KEY_CHARS = 512
_MAX_HANDLE_CHARS = 16
_HANDLE_RE = re.compile(rf"^[a-z]{{4,{_MAX_HANDLE_CHARS}}}$")
_ALPHABET = "abcdefghijklmnopqrstuvwxyz"
_SYLLABLES = (
    "ba", "be", "bi", "bo",
    "da", "de", "di", "do",
    "fa", "fe", "fi", "fo",
    "ga", "ge", "gi", "go",
    "ha", "he", "hi", "ho",
    "ja", "je", "ji", "jo",
    "ka", "ke", "ki", "ko", "ku",
    "la", "le", "li", "lo", "lu",
    "ma", "me", "mi", "mo", "mu",
    "na", "ne", "ni", "no", "nu",
    "pa", "pe", "pi", "po",
    "ra", "re", "ri", "ro", "ru",
    "sa", "se", "si", "so", "su",
    "ta", "te", "ti", "to", "tu",
    "va",
)
_END_SYLLABLES = (
    "la", "le", "li", "lo", "lu",
    "ma", "me", "mi", "mo", "mu",
    "na", "ne", "ni", "no", "nu",
    "ra", "re", "ri", "ro", "ru",
    "sa", "se", "si", "so", "su",
    "ta", "te", "ti", "to", "tu",
    "va", "ve", "vi", "vo", "vu",
    "ya", "ye", "yi", "yo", "yu",
)
_SYLLABLE_COUNTS = (2, 3, 4)
_BLOCKED_NAMES = frozenset({"dago", "homo", "kike", "pedo", "rape"})

assert len(_SYLLABLES) == 64
assert len(set(_SYLLABLES)) == len(_SYLLABLES)
assert len(_END_SYLLABLES) == 40
assert len(set(_END_SYLLABLES)) == len(_END_SYLLABLES)


class SessionHandlePayload(TypedDict):
    id: str
    name: str


@dataclass(frozen=True, slots=True)
class SessionHandle:
    """Public identity plus the private key used for internal routing."""

    id: str
    name: str
    session_key: str

    def public_payload(self) -> SessionHandlePayload:
        return {"id": self.id, "name": self.name}


def normalize_session_handle(value: str) -> str:
    """Return the canonical bare handle accepted at model and UI boundaries."""
    name = value.strip().removeprefix("@").casefold()
    if _HANDLE_RE.fullmatch(name) is None:
        raise ValueError("session handle is invalid")
    return name


def session_handle_for_name(session_key: str, name: str) -> SessionHandle:
    """Build a trusted handle from a persisted name and its private session key."""
    key = _clean_session_key(session_key)
    normalized = normalize_session_handle(name)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return SessionHandle(
        id=f"handle_{digest[:32]}",
        name=normalized,
        session_key=key,
    )


def _clean_session_key(value: str) -> str:
    key = value.strip()
    if not key or len(key) > _MAX_SESSION_KEY_CHARS:
        raise ValueError("session key is invalid")
    return key


def _tier_size(syllable_count: int) -> int:
    return len(_SYLLABLES) ** (syllable_count - 1) * len(_END_SYLLABLES)


def _name_parts_at(syllable_count: int, index: int) -> tuple[str, ...]:
    """Decode one permutation index without materializing the candidate space."""
    size = _tier_size(syllable_count)
    if not 0 <= index < size:
        raise ValueError("session handle candidate index is invalid")
    choices: list[str] = []
    index, ending = divmod(index, len(_END_SYLLABLES))
    choices.append(_END_SYLLABLES[ending])
    for _ in range(syllable_count - 1):
        index, syllable = divmod(index, len(_SYLLABLES))
        choices.append(_SYLLABLES[syllable])
    choices.reverse()
    return tuple(choices)


def _candidate_indexes(syllable_count: int):
    """Visit every candidate once in a stable, non-alphabetical order."""
    size = _tier_size(syllable_count)
    seed = hashlib.sha256(f"nanobot-handle-v1:{syllable_count}".encode()).digest()
    start = int.from_bytes(seed[:8], "big") % size
    step = int.from_bytes(seed[8:16], "big") % size or 1
    while math.gcd(step, size) != 1:
        step += 1
    for offset in range(size):
        yield (start + offset * step) % size


def _iter_candidate_names() -> Iterator[str]:
    for syllable_count in _SYLLABLE_COUNTS:
        for index in _candidate_indexes(syllable_count):
            parts = _name_parts_at(syllable_count, index)
            if len(set(parts)) != len(parts):
                continue
            yield "".join(parts)


def _allocate_name(used: set[str]) -> str:
    for name in _iter_candidate_names():
        if name not in used and name not in _BLOCKED_NAMES:
            return name
    while True:
        name = "".join(secrets.choice(_ALPHABET) for _ in range(12))
        if name not in used and name not in _BLOCKED_NAMES:
            return name


def _is_delivery_only_session(messages: list[dict[str, Any]]) -> bool:
    """True when every visible message is an outbound channel-delivery receipt.

    A session that has never received a user turn is not a resident; it is
    a persistence artifact from the message tool. Such sessions must not
    mint handles in the roster.
    """
    if not messages:
        return False
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            return False
        if role != "assistant":
            return False
        if not msg.get("_channel_delivery"):
            return False
    return True


class SessionHandleResolver:
    """Allocate and resolve handles stored in canonical session metadata."""

    def __init__(self, sessions: SessionManager) -> None:
        self._sessions = sessions

    def _is_delivery_only(self, key: str) -> bool:
        payload = self._sessions.read_session_file(key)
        if payload is None:
            return False
        messages = payload.get("messages") or []
        return _is_delivery_only_session(messages)

    def _allocate_reserved(self, used: set[str], session_key: str) -> str | None:
        """Pick a name no shore has ever held and RESERVE it in the census first.

        Ticket #1190: the name is reserved in the canonical census BEFORE the
        session metadata is written. CensusUnavailable (absent, unreadable,
        malformed) means no allocation at all — the session stays unnamed
        rather than get a name nobody checked.

        On a shore with no census of its own (the pod), IDENTITY_DOOR_ENV names
        the canonical reservation door and the reservation is taken there.
        """
        import os

        if os.environ.get(IDENTITY_DOOR_ENV, "").strip():
            return self._allocate_via_door(used, session_key)
        sessions_dir = getattr(self._sessions, "sessions_dir", None)
        path = identity_census.census_path(sessions_dir)
        try:
            census = identity_census.load(path)
        except identity_census.CensusUnavailable as exc:
            logger.warning(
                "session handle allocation refused: %s (census is the gate; no guess)",
                exc,
            )
            return None
        held = identity_census.held_names(census)
        for name in _iter_candidate_names():
            if name in used or name in held or name in _BLOCKED_NAMES:
                continue
            if identity_census.reserve(
                path, name, session_key=session_key, source="allocator"
            ):
                return name
            held.add(name)
        return None

    def _allocate_via_door(self, used: set[str], session_key: str) -> str | None:
        """Reserve a candidate through the canonical reservation door (#1190, pod side).

        The door is the only place the reservation is taken; this shore holds no
        census copy. ANY failure — key missing, door unreachable, non-200, a body
        without `reserved` — returns None: the session stays unnamed. There is no
        local fallback (a guess is what this whole gate exists to stop).
        """
        import json as _json
        import os
        import urllib.request
        from pathlib import Path as _Path

        url = os.environ.get(IDENTITY_DOOR_ENV, "").strip()
        key_file = os.environ.get(IDENTITY_DOOR_KEY_ENV, "").strip()
        try:
            key = (
                _Path(key_file).expanduser().read_text(encoding="utf-8").strip()
                if key_file
                else ""
            )
        except OSError as exc:
            logger.warning("session handle allocation refused: identity door key unreadable (%s)", exc)
            return None
        if not key:
            logger.warning("session handle allocation refused: identity door key missing")
            return None
        for name in _iter_candidate_names():
            if name in used or name in _BLOCKED_NAMES:
                continue
            payload = _json.dumps(
                {"name": name, "session_key": session_key, "shore": "pod"}
            ).encode("utf-8")
            req = urllib.request.Request(url, data=payload, method="POST")
            req.add_header("Content-Type", "application/json")
            req.add_header("X-Door-Key", key)
            try:
                with urllib.request.urlopen(req, timeout=IDENTITY_DOOR_TIMEOUT_S) as resp:
                    answer = _json.loads(resp.read() or b"{}")
            except Exception as exc:  # unreachable / non-200 / malformed
                logger.warning(
                    "session handle allocation refused: identity door failed (%s: %s); "
                    "session stays unnamed",
                    type(exc).__name__, exc,
                )
                return None
            if not isinstance(answer, dict):
                logger.warning("session handle allocation refused: identity door answered non-object")
                return None
            if answer.get("reserved") is True:
                return name
            if answer.get("reserved") is False:
                used.add(name)  # held by another bearer: next candidate
                continue
            logger.warning(
                "session handle allocation refused: identity door answered without a 'reserved' field"
            )
            return None
        return None

    def _ensure_all(self) -> dict[str, SessionHandle]:
        with self._sessions.locked_session_files():
            rows = sorted(
                self._sessions.list_sessions(),
                key=lambda row: (
                    str(row.get("created_at", "")),
                    str(row.get("key", "")),
                ),
            )
            used: set[str] = set()
            names: dict[str, str] = {}
            pending: list[str] = []
            for row in rows:
                raw_key: Any = row.get("key")
                if not isinstance(raw_key, str):
                    continue
                payload = self._sessions.read_session_metadata(raw_key)
                raw_metadata = payload.get("metadata") if payload is not None else None
                metadata = (
                    cast(dict[str, Any], raw_metadata)
                    if isinstance(raw_metadata, dict)
                    else {}
                )

                # HOUSE LAW: delivery-only artifacts do not mint handles.
                flagged = metadata.get(_DELIVERY_ONLY_METADATA_KEY)
                if flagged:
                    if not self._is_delivery_only(raw_key):
                        # Session has come alive since it was flagged; clear it.
                        self._sessions.update_session_metadata(
                            raw_key,
                            {_DELIVERY_ONLY_METADATA_KEY: False},
                        )
                    else:
                        continue
                elif self._is_delivery_only(raw_key):
                    # First time seeing a ghost; flag it and withhold a handle.
                    self._sessions.update_session_metadata(
                        raw_key,
                        {_DELIVERY_ONLY_METADATA_KEY: True,
                         SESSION_HANDLE_METADATA_KEY: ""},
                    )
                    continue

                raw_name = metadata.get(SESSION_HANDLE_METADATA_KEY)
                try:
                    name = normalize_session_handle(raw_name) if isinstance(raw_name, str) else ""
                except ValueError:
                    name = ""
                if not name or name in used:
                    pending.append(raw_key)
                    continue
                names[raw_key] = name
                used.add(name)

            for key in pending:
                if self._is_delivery_only(key):
                    self._sessions.update_session_metadata(
                        key,
                        {_DELIVERY_ONLY_METADATA_KEY: True},
                        fsync=True,
                    )
                    continue
                name = self._allocate_reserved(used, key)
                if not name:
                    continue
                if not self._sessions.update_session_metadata(
                    key,
                    {SESSION_HANDLE_METADATA_KEY: name},
                    fsync=True,
                ):
                    continue
                names[key] = name
                used.add(name)

            return {
                key: session_handle_for_name(key, name)
                for key, name in names.items()
            }

    def handle_for_session(self, session_key: str) -> SessionHandle | None:
        try:
            key = _clean_session_key(session_key)
        except ValueError:
            return None
        return self._ensure_all().get(key)

    def list_all(self) -> list[SessionHandle]:
        return sorted(self._ensure_all().values(), key=lambda handle: handle.name)

    def list_all_by_key(self) -> dict[str, SessionHandle]:
        return self._ensure_all()

    def resolve(self, name: str) -> SessionHandle | None:
        try:
            normalized = normalize_session_handle(name)
        except ValueError:
            return None
        return next(
            (
                handle
                for handle in self._ensure_all().values()
                if handle.name == normalized
            ),
            None,
        )
