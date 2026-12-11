"""#148: the stop-session control's matrix, with no socket and no resident on the line.

The desk's rejection named the rows it wants:

    POST/405 · wrong/missing secret · exact one-session cancellation/drain controls

`dispatch()` is the whole decision, so every row below is one call with a fake `publish`.
The socket code in `gateway_runtime._health_server` only reads bytes and writes the reply;
if a row here passes and the route still misbehaves, the fault is in the wire, not in the
policy — which is the split that makes this file worth having.

WHY "publishes nothing" is asserted on every refusal: the defect this ticket exists for was
a control that acted when it should have refused. A refusal that still publishes is the same
bug wearing a status code.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from nanobot.gateway import stop_route

SECRET = "control-secret-for-the-test"
CHANNEL = "websocket"
CHAT = "0c417c1f-ba82-4ba2-a969-86fa50ffe6a3"


class _Publisher:
    def __init__(self) -> None:
        self.published: list[tuple[str, str]] = []

    async def __call__(self, channel: str, chat_id: str) -> None:
        self.published.append((channel, chat_id))


def _call(*, method="POST", headers=None, body=None, secret=SECRET, path_hint="h:18790/stop-session"):
    pub = _Publisher()
    payload = body if body is not None else json.dumps(
        {"channel": CHANNEL, "chat_id": CHAT}
    ).encode()
    reply = asyncio.run(stop_route.dispatch(
        method=method,
        headers=headers if headers is not None else {stop_route.SECRET_HEADER: SECRET},
        body=payload,
        secret=secret,
        publish=pub,
        path_hint=path_hint,
    ))
    return reply, pub


def _hdr(reply, name: str) -> str:
    for key, value in reply.extra_headers:
        if key.lower() == name.lower():
            return value
    return ""


def test_a_get_is_405_with_allow_post_and_publishes_nothing():
    reply, pub = _call(method="GET")

    assert reply.status.startswith("405"), reply
    assert _hdr(reply, "Allow") == "POST"
    assert "/stop-session" in reply.body, "the caller must be told where the control is"
    assert pub.published == []


def test_every_other_method_is_405_too():
    for method in ("PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"):
        reply, pub = _call(method=method)
        assert reply.status.startswith("405"), (method, reply)
        assert pub.published == [], method


def test_no_secret_configured_is_503_and_publishes_nothing():
    """THE branch that mattered: an empty config used to mean 'no credential required'."""
    reply, pub = _call(secret="")

    assert reply.status.startswith("503"), reply
    assert "gateway.stop_session_secret" in reply.body, "a refusal names what is missing"
    assert pub.published == []


def test_a_wrong_secret_is_401_and_publishes_nothing():
    reply, pub = _call(headers={stop_route.SECRET_HEADER: "not-the-secret"})

    assert reply.status.startswith("401"), reply
    assert pub.published == []


def test_a_missing_secret_is_401_and_publishes_nothing():
    reply, pub = _call(headers={})

    assert reply.status.startswith("401"), reply
    assert pub.published == []


def test_a_bearer_is_accepted_as_the_same_credential():
    """Two spellings, one secret: curl and an HTTP library both need a way in."""
    reply, pub = _call(headers={"authorization": f"Bearer {SECRET}"})

    assert reply.status.startswith("200"), reply
    assert pub.published == [(CHANNEL, CHAT)]


def test_the_right_secret_stops_exactly_one_session_and_nothing_wider():
    reply, pub = _call()

    assert reply.status.startswith("200"), reply
    assert pub.published == [(CHANNEL, CHAT)], "one call, one session, nothing else"
    body = json.loads(reply.body)
    assert body["ok"] is True
    assert body["channel"] == CHANNEL and body["chat_id"] == CHAT
    # the reply describes ONE session: no hint of a second, no wildcard, no "all"
    assert "all" not in json.dumps(body).lower().replace("cancelled", "")


def test_the_body_must_name_both_halves_of_a_session():
    for payload in ({}, {"channel": CHANNEL}, {"chat_id": CHAT},
                    {"channel": "", "chat_id": CHAT}):
        reply, pub = _call(body=json.dumps(payload).encode())
        assert reply.status.startswith("400"), (payload, reply)
        assert pub.published == [], payload


def test_an_oversized_name_is_refused_rather_than_truncated():
    reply, pub = _call(body=json.dumps(
        {"channel": CHANNEL, "chat_id": "x" * 129}
    ).encode())

    assert reply.status.startswith("400"), reply
    assert pub.published == []


def test_a_body_that_is_not_json_is_400_not_a_guess():
    reply, pub = _call(body=b"channel=websocket&chat_id=x")

    assert reply.status.startswith("400"), reply
    assert pub.published == []


def test_the_moved_sentence_names_the_real_path():
    reply, _ = _call(method="GET", path_hint="127.0.0.1:18790/stop-session")
    assert "127.0.0.1:18790/stop-session" in reply.body
