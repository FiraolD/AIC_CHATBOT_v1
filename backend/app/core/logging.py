"""Structured JSON logging with request-id correlation."""
import json
import logging
import re
import sys
from datetime import datetime, timezone

from .context import get_request_id

_SENSITIVE_HEADER_PAIR = re.compile(
    r"""(?ix)
    (?P<prefix>(?:b)?['"](?:authorization|proxy-authorization|cookie|set-cookie|x-api-key)['"]\s*,\s*(?:b)?['"])
    (?P<value>.*?)
    (?P<quote>['"])
    """
)
_SENSITIVE_HEADER_MAPPING = re.compile(
    r"""(?ix)
    (?P<prefix>['"](?:authorization|proxy-authorization|cookie|set-cookie|x-api-key)['"]\s*:\s*['"])
    (?P<value>.*?)
    (?P<quote>['"])
    """
)
_SENSITIVE_HEADER_TEXT = re.compile(
    r"(?i)(?P<prefix>\b(?:authorization|proxy-authorization|cookie|set-cookie|x-api-key)\s*:\s*)(?P<value>[^,\]\r\n]+)"
)
_STRUCTURED_FIELDS = (
    "stream_outcome",
    "duration_seconds",
    "history_duration_seconds",
    "retrieval_duration_seconds",
    "generation_duration_seconds",
    "time_to_first_token_seconds",
    "token_chunks",
)


def _redact_sensitive_headers(message: str) -> str:
    for pattern in (_SENSITIVE_HEADER_PAIR, _SENSITIVE_HEADER_MAPPING):
        message = pattern.sub(
            lambda match: (
                f"{match.group('prefix')}[REDACTED]{match.group('quote')}"
            ),
            message,
        )
    return _SENSITIVE_HEADER_TEXT.sub(
        lambda match: f"{match.group('prefix')}[REDACTED]",
        message,
    )


class JsonFormatter(logging.Formatter):
    """Single-line JSON log records, enriched with the request correlation id."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "request_id": get_request_id(),
            "message": _redact_sensitive_headers(record.getMessage()),
        }
        for field in _STRUCTURED_FIELDS:
            if hasattr(record, field):
                payload[field] = getattr(record, field)
        if record.exc_info:
            payload["exception"] = _redact_sensitive_headers(
                self.formatException(record.exc_info)
            )
        return json.dumps(payload, ensure_ascii=True, default=str)


def setup_logging(level: str = "INFO") -> None:
    """Configure root logging once at application startup."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    # Replace any pre-existing handlers (e.g. basicConfig) with our JSON handler
    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)

    # Keep noisy third-party loggers at a sane level
    for noisy in (
        "httpx",
        "httpcore",
        "httpx2",
        "httpcore2",
        "openai._base_client",
        "sentence_transformers",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)
