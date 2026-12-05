"""The API's front door (kiakia/api/guard.py, review SEC-3), on a tiny app: no database needed."""

import stat

from fastapi import FastAPI
from fastapi.testclient import TestClient

from kiakia.api.guard import ApiGuard, load_or_create_token

TOKEN = "t" * 43
ORIGINS = frozenset({"http://localhost:5173"})


def client() -> TestClient:
    app = FastAPI()
    app.add_middleware(ApiGuard, token=TOKEN, allowed_origins=ORIGINS)

    @app.post("/v1/conversations/1/triage")
    def triage() -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return TestClient(app)


def test_the_token_is_required_and_checked():
    c = client()
    missing = c.post("/v1/conversations/1/triage")
    assert missing.status_code == 401 and missing.headers["content-type"] == "application/problem+json"
    assert missing.json()["type"].endswith("/unauthorized")
    assert c.post("/v1/conversations/1/triage", headers={"X-Kiakia-Token": "wrong"}).status_code == 401
    assert c.post("/v1/conversations/1/triage", headers={"X-Kiakia-Token": TOKEN}).status_code == 200


def test_cross_site_requests_are_refused_even_with_the_token():
    c = client()
    for headers in (
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
    ):
        r = c.post("/v1/conversations/1/triage", headers={"X-Kiakia-Token": TOKEN, **headers})
        assert r.status_code == 403, headers
        assert r.json()["type"].endswith("/cross-site-request")
    ok = {"X-Kiakia-Token": TOKEN, "Sec-Fetch-Site": "same-origin", "Origin": "http://localhost:5173"}
    assert c.post("/v1/conversations/1/triage", headers=ok).status_code == 200


def test_health_stays_open():
    assert client().get("/health").status_code == 200


def test_token_file_is_created_once_and_private(tmp_path):
    path = tmp_path / ".kiakia" / ".env"
    first = load_or_create_token(path)
    assert len(first) >= 32 and load_or_create_token(path) == first
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert f"KIAKIA_API_TOKEN={first}" in path.read_text()  # the format Vite's loadEnv reads
