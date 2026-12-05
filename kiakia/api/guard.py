"""The API's front door (review SEC-3): a per-install token, and no cross-site requests.

Before this, anything that could reach 127.0.0.1:8000 could read every customer and run the
triage agent: any program on the laptop, and any website you visit, because a plain form POST
is a "simple" request that browsers send without asking (CSRF).

Two checks on every /v1 request:

1. **A secret token** in the `X-Kiakia-Token` header, compared in constant time. It is made
   once per install (32 random bytes) and kept in `.kiakia/.env`, readable only by you.
   The browser never sees it: the Vite dev server adds it when it forwards /v1 calls. A web page
   on another site can't read the file, so it can't call the API directly.
2. **Same-site only.** Browsers say where a request comes from (`Sec-Fetch-Site`, `Origin`).
   A request from another site, even one sent to the Vite server that adds the token, is refused.
   Tools like curl send neither header and still need the token.

/health stays open (it says only "up" and whether this is the demo), for start.sh's wait loop.
"""

import hmac
import json
import os
import secrets
from pathlib import Path

from starlette.types import ASGIApp, Receive, Scope, Send

TOKEN_HEADER = "x-kiakia-token"  # noqa: S105 (a header name, not a secret)
DEFAULT_TOKEN_FILE = Path(__file__).resolve().parents[2] / ".kiakia" / ".env"
_VAR = "KIAKIA_API_TOKEN="  # an env-file line, so Vite's loadEnv can read it too
_CROSS_SITE = {b"cross-site", b"same-site"}  # same-site = another port or subdomain: still not us


def main() -> None:
    """`python -m kiakia.api.guard`: make sure the token exists (scripts/start.sh runs this first)."""
    load_or_create_token()


def load_or_create_token(path: Path = DEFAULT_TOKEN_FILE) -> str:
    """The install's API token, created on first use with permissions 0600 (owner only)."""
    try:
        for line in path.read_text().splitlines():
            if line.startswith(_VAR) and len(line) >= len(_VAR) + 32:
                return line[len(_VAR) :].strip()
    except FileNotFoundError:
        pass
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"# Kiakia's API token (review SEC-3). Secret: never share or commit it.\n{_VAR}{token}\n")
    return token


class ApiGuard:
    def __init__(self, app: ASGIApp, token: str, allowed_origins: frozenset[str]) -> None:
        self.app = app
        self.token = token.encode()
        self.allowed_origins = allowed_origins

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith("/v1/"):
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        origin = headers.get(b"origin")
        if headers.get(b"sec-fetch-site") in _CROSS_SITE or (
            origin is not None and origin.decode("latin-1") not in self.allowed_origins
        ):
            await _problem(
                scope,
                send,
                403,
                "cross-site-request",
                "Requests from other sites are refused",
                "Kiakia only answers its own pages.",
            )
            return
        given = headers.get(TOKEN_HEADER.encode(), b"")
        if not hmac.compare_digest(given, self.token):
            await _problem(
                scope,
                send,
                401,
                "unauthorized",
                "Missing or wrong API token",
                "Send the install's token in X-Kiakia-Token (the web app does this for you).",
            )
            return
        await self.app(scope, receive, send)


async def _problem(scope: Scope, send: Send, status: int, slug: str, title: str, detail: str) -> None:
    body = json.dumps(
        {
            "type": "https://kiakia.app/problems/" + slug,
            "title": title,
            "status": status,
            "detail": detail,
            "instance": scope.get("path", ""),
        }
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/problem+json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


if __name__ == "__main__":
    main()
