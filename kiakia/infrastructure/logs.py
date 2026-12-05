"""Logs never carry customer details (review SEC-10).

Database errors quote the failing values ("DETAIL: Key (external_id)=(+2348025550123) already
exists"), and a traceback can include a message text. This formatter redacts the WHOLE output
(message and traceback): key details, email addresses and phone-like numbers, and Telegram bot
tokens in URLs. Debugging keeps the error class, the place and the SQLSTATE.
"""

import logging
import re
import sys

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
        return redact(super().format(record))


def setup_logging(level: int = logging.INFO, stream: object = None) -> None:
    """Root logging with redaction. `stream` defaults to stderr (stdout is MCP's protocol)."""
    handler = logging.StreamHandler(stream or sys.stderr)  # type: ignore[arg-type]
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
