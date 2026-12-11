"""#148: the WebUI's stop-session route no longer acts at all — it points at the real one.

WHY THIS EXISTS, in three dates. 2026-12-07: the route published `/stop` for one session on
a GET, and its only guard short-circuited when no secret was configured — on TheMachine
that meant any mesh-sealed host, or a browser address bar, could stop a resident's turn.
2026-12-08: it failed closed (no secret -> 503, wrong credential -> 401). 2026-12-11: the
desk rejected that as the fix — *bearer-on-GET is a different design, not a silent
substitute* — because a method is part of what a control is.

So the control moved to the gateway's own HTTP server, where a method really is a method:

    POST /stop-session      X-Stop-Secret: <secret>      {"channel": ..., "chat_id": ...}

and this route answers every method with 405 and `Allow: POST`. It was kept rather than
deleted so that a stale caller is told where the control went, instead of getting a 404
that reads like a bug.

The rows below are deliberately thin: this handler must ACT ON NOTHING, whatever it is
asked and whatever credential it is offered. The behaviour that matters is in
`tests/gateway/test_stop_route.py`.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import cast

from websockets.datastructures import Headers
from websockets.http11 import Request as WsRequest

from nanobot.channels.websocket.runtime import WebSocketConfig
from nanobot.webui.ws_http import GatewayHTTPHandler

SECRET = "control-secret-for-the-test"
PATH = "/api/webui/stop-session?channel=websocket&chat_id=0c417c1f-ba82-4ba2-a969-86fa50ffe6a3"


class _Bus:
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


def _request(*, bearer: str | None = None) -> WsRequest:
    headers = Headers({"Authorization": f"Bearer {bearer}"} if bearer else {})
    return cast(WsRequest, SimpleNamespace(headers=headers, path=PATH))


def _call(handler: GatewayHTTPHandler, request: WsRequest):
    return asyncio.run(handler._handle_stop_session(request))


def _allow_header(response) -> str:
    headers = getattr(response, "headers", None) or {}
    for name, value in dict(headers).items():
        if name.lower() == "allow":
            return value
    return ""


def test_a_get_is_405_with_allow_post_and_publishes_nothing():
    handler, bus = _handler(secret=SECRET)

    response = _call(handler, _request())

    assert getattr(response, "status_code", None) == 405, response
    assert _allow_header(response) == "POST", dict(getattr(response, "headers", {}) or {})
    assert b"/stop-session" in response.body, response.body
    assert bus.published == [], "this route must act on nothing"


def test_the_old_bearer_opens_nothing_here():
    """The credential that used to work on this URL now buys a 405 and a sentence.

    This is the row the desk's rejection is about: method is not a detail, and a caller
    holding a real secret must be moved to the endpoint that *is* the control.
    """
    handler, bus = _handler(secret=SECRET)

    response = _call(handler, _request(bearer=SECRET))

    assert getattr(response, "status_code", None) == 405, response
    assert bus.published == []


def test_no_configuration_makes_this_route_act():
    handler, bus = _handler(secret=None)

    response = _call(handler, _request())

    assert getattr(response, "status_code", None) == 405, response
    assert bus.published == []
