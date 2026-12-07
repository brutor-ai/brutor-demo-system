"""No run handle in the log.

Every answer the gateway gives the fraud screener carries a run handle in
`x-brutor-run-id` (a handle of the caller's run, issued to the fraud screener).
The screener does not keep it: its one model call per task joins the caller's
run through the signed delegation chain, which a run header beside it would not
change. Its own log lines never name a handle; the libraries' may (httpcore
logs response headers at DEBUG), so the redactor below is installed on every
handler of the root logger at start.
"""

from __future__ import annotations

import logging
import re

# Any run handle inside a text: `brr_<version>.<kid>.<sealed>`.
HANDLE_IN_TEXT = re.compile(r"brr_[A-Za-z0-9]+\.[A-Za-z0-9-]{1,16}\.[A-Za-z0-9_-]+")


class HandleRedactor(logging.Filter):
    """Replaces every run handle in a record with `<run handle>`."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if "brr_" in message:
            record.msg = HANDLE_IN_TEXT.sub("<run handle>", message)
            record.args = None
        return True


def install_handle_redactor(logger: logging.Logger | None = None) -> HandleRedactor:
    """Put one HandleRedactor on every handler of `logger` (the root logger by default)."""
    target = logger or logging.getLogger()
    redactor = HandleRedactor()
    for handler in target.handlers:
        if not any(isinstance(f, HandleRedactor) for f in handler.filters):
            handler.addFilter(redactor)
    return redactor
