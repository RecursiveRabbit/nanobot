"""The stop-session control, on a real HTTP endpoint (#148).

WHY THIS EXISTS. `/api/webui/stop-session` was a state-changing GET: it published `/stop`
for one session, cancelling that session's active tasks and draining its pending queue. A
prefetcher, a scanner, a copied URL or a browser address bar could do that. Worse, the only
guard short-circuited when no secret was configured, so on TheMachine (both credential
fields empty) the call needed no credential at all — measured 2026-12-07, fixed by failing
closed the same night.

THE HALF THAT COULD NOT BE BUILT THERE. The WebUI is served by
`websockets.asyncio.server.serve`; its HTTP path answers GET and aborts anything else —
measured as three POSTs (empty, JSON, chunked) all returning an empty reply with no status
at all. So "POST-only with a 405 for GET" could not be built on that listener: a 405 would
have removed the only invocation that reached the handler. The desk rejected the
substitution (2026-12-11): *bearer-on-GET is a different design, not a silent substitute.*

THE FIX. The control moves to the gateway's own HTTP server — the one that already serves
`/health` on the gateway port — where a method really is a method:

    POST /stop-session      X-Stop-Secret: <secret>      {"channel": "...", "chat_id": "..."}
    GET  /stop-session      405, Allow: POST
    no secret configured    503, and NOTHING is published
    wrong/missing secret    401, and NOTHING is published

`gateway.stop_session_secret` is its own credential on purpose: "may stop a resident" and
"may obtain a WebUI session" should not be the same secret, and the WebUI bootstrap flow is
untouched.

WHAT THIS MODULE IS AND IS NOT. It is the decision, with no socket in it: the caller reads
the request and `dispatch()` decides. That is what makes the matrix below testable without
a port, an event loop, or a resident's turn on the line.
"""

from __future__ import annotations

import hmac
import json
from typing import Any, Awaitable, Callable, NamedTuple

STOP_PATH = "/stop-session"
SECRET_HEADER = "x-stop-secret"
MAX_BODY = 4096

#: The one sentence a caller gets when the box has no credential configured. It names the
#: setting, because an operator who cannot use a control needs to know what is missing
#: rather than that something went wrong.
NO_SECRET = (
    "stop-session has no control secret configured and will not act without one. Set "
    "gateway.stop_session_secret to enable it; the WebUI bootstrap secret is deliberately "
    "NOT accepted here, because 'may stop a resident' and 'may obtain a session' are "
    "different powers."
)
MOVED = (
    "stop-session is POST-only, on the gateway's HTTP server: POST %s with "
    "X-Stop-Secret. This route answers GET so that a stale caller is told where the "
    "control went, and it acts on nothing."
)


class Reply(NamedTuple):
    status: str
    content_type: str
    body: str
    extra_headers: list[tuple[str, str]]


def _header(headers: dict[str, str], name: str) -> str:
    return str(headers.get(name.lower(), "") or "").strip()


def given_secret(headers: dict[str, str]) -> str:
    """The credential the caller offered: X-Stop-Secret first, then a bearer.

    Two spellings because two kinds of client exist — curl and an HTTP library — and a
    header is a header. Neither is a query string: a secret in a URL ends up in logs,
    shell history and referrers, which is the failure this control exists to prevent.
    """
    direct = _header(headers, SECRET_HEADER)
    if direct:
        return direct
    auth = _header(headers, "authorization")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


async def dispatch(
    *,
    method: str,
    headers: dict[str, str],
    body: bytes,
    secret: str,
    publish: Callable[[str, str], Awaitable[None]],
    path_hint: str = "<host>:<gateway-port>" + STOP_PATH,
) -> Reply:
    """Decide one /stop-session request. Publishes at most once, and only on 200."""
    method = (method or "").upper()

    if method != "POST":
        return Reply(
            "405 Method Not Allowed", "text/plain; charset=utf-8",
            MOVED % path_hint,
            [("Allow", "POST")],
        )

    secret = str(secret or "").strip()
    if not secret:
        return Reply("503 Service Unavailable", "text/plain; charset=utf-8", NO_SECRET, [])

    offered = given_secret(headers)
    if not offered or not hmac.compare_digest(offered, secret):
        return Reply("401 Unauthorized", "text/plain; charset=utf-8", "Unauthorized", [])

    try:
        payload: Any = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return Reply(
            "400 Bad Request", "text/plain; charset=utf-8",
            'body must be JSON: {"channel": "...", "chat_id": "..."}', [],
        )
    if not isinstance(payload, dict):
        return Reply(
            "400 Bad Request", "text/plain; charset=utf-8",
            'body must be a JSON object: {"channel": "...", "chat_id": "..."}', [],
        )
    channel = str(payload.get("channel") or "").strip()
    chat_id = str(payload.get("chat_id") or "").strip()
    # Bounded because they name a session, and a name that is longer than any real one is
    # either a mistake or an attempt to make the caller's log lie about what it asked for.
    if not channel or not chat_id or len(channel) > 64 or len(chat_id) > 128:
        return Reply(
            "400 Bad Request", "text/plain; charset=utf-8",
            "channel and chat_id are required, and each names exactly one session "
            "(channel <= 64 chars, chat_id <= 128).", [],
        )

    await publish(channel, chat_id)
    return Reply(
        "200 OK", "application/json",
        json.dumps({"ok": True, "channel": channel, "chat_id": chat_id,
                    "stopped": "one session: its active turn cancelled, its queue drained"}),
        [],
    )
