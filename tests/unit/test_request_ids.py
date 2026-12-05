"""Request ids and log formats (review ARC-13)."""

import io
import json
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient

from kiakia.api.request_ids import RequestContext
from kiakia.infrastructure.logs import request_id, setup_logging


def make_app() -> FastAPI:
    app = FastAPI()

    @app.get("/x")
    def x() -> dict[str, str]:
        logging.getLogger("test").info("handling for +2348031234567")
        return {"id": request_id.get()}

    app.add_middleware(RequestContext)
    return app


def test_every_response_gets_an_id_and_a_plain_given_one_is_kept():
    client = TestClient(make_app())
    made = client.get("/x")
    assert len(made.headers["x-request-id"]) == 32 and made.json()["id"] == made.headers["x-request-id"]
    kept = client.get("/x", headers={"X-Request-Id": "abc-123"})
    assert kept.headers["x-request-id"] == "abc-123"
    odd = client.get("/x", headers={"X-Request-Id": "<script>"})  # not plain: replaced
    assert odd.headers["x-request-id"] != "<script>"


def test_log_lines_carry_the_request_id_and_stay_redacted():
    out = io.StringIO()
    setup_logging(logging.DEBUG, out, json_lines=True)
    try:
        TestClient(make_app()).get("/x", headers={"X-Request-Id": "req-1"})
    finally:
        setup_logging(logging.WARNING)
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    handled = next(e for e in lines if e["logger"] == "test")
    assert handled["request_id"] == "req-1" and "<number>" in handled["message"]
    access = next(e for e in lines if e["logger"] == "kiakia.api.access")
    assert access["message"].startswith("GET /x 200")
