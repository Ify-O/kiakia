"""One id per request, in the response and in every log line (review ARC-13).

The id comes from the caller's `X-Request-Id` (if it is a short, plain token) or is made here.
It is kept in a context variable, so any log line written while handling the request carries it,
and one access line per request records method, path, status and time taken (debug level,
unless the request failed or was slow). Paths hold only
ids, never customer details, and the log formatter redacts anything that slips through.
"""

import logging
import re
import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from kiakia.infrastructure.logs import request_id

HEADER = b"x-request-id"
_VALID = re.compile(rb"^[A-Za-z0-9_-]{1,64}$")
access = logging.getLogger("kiakia.api.access")
SLOW_MS = 1000


class RequestContext:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        given = dict(scope.get("headers", [])).get(HEADER, b"")
        rid = given.decode() if _VALID.match(given) else uuid.uuid4().hex
        token = request_id.set(rid)
        started = time.perf_counter()
        status = 500

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [*message.get("headers", []), (HEADER, rid.encode())]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            ms = (time.perf_counter() - started) * 1000
            # The web app polls every few seconds, so ordinary requests are debug-level; failed or
            # slow ones (e.g. a long AI call) show by default.
            level = logging.WARNING if status >= 500 else logging.INFO if ms >= SLOW_MS else logging.DEBUG
            access.log(level, "%s %s %s %.0f ms", scope.get("method", ""), scope.get("path", ""), status, ms)
            request_id.reset(token)
