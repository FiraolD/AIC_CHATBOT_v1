import json
import logging

from app.core.logging import JsonFormatter


def test_json_formatter_redacts_sensitive_http_headers():
    record = logging.LogRecord(
        name="httpcore2",
        level=logging.DEBUG,
        pathname=__file__,
        lineno=1,
        msg=(
            "headers=[(b'set-cookie', b'__cf_bm=private-cookie'), "
            "(b'authorization', b'Bearer private-token')]"
        ),
        args=(),
        exc_info=None,
    )

    formatted = JsonFormatter().format(record)

    assert "private-cookie" not in formatted
    assert "private-token" not in formatted
    assert formatted.count("[REDACTED]") == 2
    assert json.loads(formatted)["logger"] == "httpcore2"


def test_json_formatter_escapes_unicode_for_console_compatibility():
    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="✅ Ready",
        args=(),
        exc_info=None,
    )

    formatted = JsonFormatter().format(record)

    assert "✅" not in formatted
    assert "\\u2705" in formatted
    assert json.loads(formatted)["message"] == "✅ Ready"
