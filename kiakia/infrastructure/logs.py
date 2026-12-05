"""Logs never carry customer details (review SEC-10).

Database errors quote the failing values ("DETAIL: Key (external_id)=(+2348025550123) already
exists"), and a traceback can include a message text. This formatter redacts the WHOLE output
(message and traceback): key details, email addresses and phone-like numbers, and Telegram bot
tokens in URLs. Debugging keeps the error class, the place and the SQLSTATE.
"""

import contextvars
import json
import logging
import os
import re
import sys
from datetime import UTC, datetime

# The id of the API request being handled, if any (api/requests.py, review ARC-13).
request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_PATTERNS = [
    (re.compile(r"(Key \()([^)]*)(\)=\()([^)]*)(\))"), r"\1\2\3…\5"),  # psycopg DETAIL values
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<email>"),
    # 9+ digits with phone-style separators; ISO dates and times are left alone.
    (re.compile(r"(?<![\w.:/-])(?!\d{4}-\d{2}-\d{2})\+?\d(?:[ ().-]?\d){8,14}(?![\w.:/-])"), "<number>"),
    (re.compile(r"bot\d+:[\w-]{30,}"), "bot<token>"),
]


def redact(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        record.request_id = request_id.get()
        return redact(super().format(record))


class JsonFormatter(RedactingFormatter):
    """One JSON object per line, for tools that collect logs. Redacted like the text format."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "request_id": request_id.get(),
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["error"] = self.formatException(record.exc_info)
        return redact(json.dumps(entry, ensure_ascii=False))


def setup_logging(level: int = logging.INFO, stream: object = None, json_lines: bool | None = None) -> None:
    """Root logging with redaction. `stream` defaults to stderr (stdout is MCP's protocol).
    `json_lines` defaults to KIAKIA_LOG_FORMAT=json. Read here, not in config.py, because logging
    starts before the settings are loaded (so a settings error can be logged)."""
    if json_lines is None:
        json_lines = os.environ.get("KIAKIA_LOG_FORMAT", "").lower() == "json"
    handler = logging.StreamHandler(stream or sys.stderr)  # type: ignore[arg-type]
    handler.setFormatter(
        JsonFormatter()
        if json_lines
        else RedactingFormatter("%(asctime)s %(levelname)s %(name)s [%(request_id)s]: %(message)s")
    )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
