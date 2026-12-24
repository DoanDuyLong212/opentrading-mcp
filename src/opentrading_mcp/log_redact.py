"""Mask secrets that providers put in URL query strings before httpx logs the URL.

httpx logs every request at INFO as ``HTTP Request: GET <full url> ...``. FRED takes its
key as ``?api_key=``, so on 2026-12-02 the key was printed in the Render logs.
"""

from __future__ import annotations

import logging
import re

_SECRET_QUERY = re.compile(
    r"(?i)([?&](?:api[_-]?key|apikey|access[_-]?token|token|secret|password|signature)=)"
    r"[^&#\s\"']+"
)


def mask_query_secrets(text: str) -> str:
    return _SECRET_QUERY.sub(r"\1***", text)


class QuerySecretFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        masked = mask_query_secrets(message)
        if masked != message:
            record.msg = masked
            record.args = ()
        return True


def install() -> None:
    """Attach the filter to the loggers that print request URLs (idempotent)."""
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        if not any(isinstance(f, QuerySecretFilter) for f in logger.filters):
            logger.addFilter(QuerySecretFilter())
