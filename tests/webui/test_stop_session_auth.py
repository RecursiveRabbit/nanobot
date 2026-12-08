"""#148: stop-session must not act without a credential, and must refuse when it has none.

WHY THIS EXISTS. The route publishes `/stop` for one session, which cancels that session's
active tasks and drains its pending queue. Measured 2026-12-07: TheMachine's config has
neither `token_issue_secret` nor `token` set, and the guard was

    secret = token_issue_secret or token
    if secret and not matches(...): 401

so with both empty the only check short-circuited and any GET on the URL stopped a
resident's turn. Every mesh-sealed host could do it, and so could a browser address bar.

The three rows below are the whole requirement: it refuses when it cannot authenticate, it
refuses a wrong credential, and with a right one it publishes exactly one `/stop` for
exactly the session named — nothing wider.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import cast

import pytest
from websockets.datastructures import Headers
from websockets.http11 import Request as WsRequest

from nanobot.channels.websocket.runtime import WebSocketConfig
from nanobot.webui.ws_http import GatewayHTTPHandler

SECRET = "control-secret-for-the-test"


class _Bus:
    """Collects what the handler publishes; publishes nothing itself."""

    def __init__(self) -> None:
        self.published: list = []

    async def publish_inbound(self, msg) -> None:
        self.published.append(msg)


def _handler(*, secret: str | None) -> tuple[GatewayHTTPHandler, _Bus]:
    handler = object.__new__(GatewayHTTPHandler)
    handler.config = WebSocketConfig(
        path="/ws",
        token_issue_secret=secret or "",
        token="",
    )
    bus = _Bus()
    handler.bus = bus  # type: ignore[assignment]
    return handler, bus


def _request(path: str, *, bearer: str | None = None) -> WsRequest:
    headers = Headers({"Authorization": f"Bearer {bearer}"} if bearer else {})
    return cast(WsRequest, SimpleNamespace(headers=headers, path=path))


def _call(handler: GatewayHTTPHandler, request: WsRequest):
    return asyncio.run(handler._handle_stop_session(request))


PATH = "/api/webui/stop-session?channel=websocket&chat_id=0c417c1f-ba82-4ba2-a969-86fa50ffe6a3"


def test_with_no_secret_configured_it_refuses_and_publishes_nothing():
    """FAIL CLOSED. This is the branch that was a no-op, and it is the one that mattered:
    an empty config used to mean 'no credential required' on a control that stops work."""
    handler, bus = _handler(secret=None)

    response = _call(handler, _request(PATH))

    assert getattr(response, "status_code", None) == 503, response
    assert bus.published == [], "a refused call must not publish a /stop"


def test_a_wrong_credential_is_401_and_publishes_nothing():
    handler, bus = _handler(secret=SECRET)

    response = _call(handler, _request(PATH, bearer="not-the-secret"))

    assert getattr(response, "status_code", None) == 401, response
    assert bus.published == []


def test_the_right_credential_stops_exactly_the_named_session():
    """One session, by channel and chat id — the cancellation and drain semantics are the
    command router's (`cmd_stop`), and this row pins that we hand it only that session."""
    handler, bus = _handler(secret=SECRET)

    response = _call(handler, _request(PATH, bearer=SECRET))

    assert getattr(response, "status_code", None) == 200, response
    assert len(bus.published) == 1
    msg = bus.published[0]
    assert msg.channel == "websocket"
    assert msg.chat_id == "0c417c1f-ba82-4ba2-a969-86fa50ffe6a3"
    assert msg.content.strip() == "/stop"
    # nothing about the message can widen the blast radius to another session
    assert msg.session_key_override is None
