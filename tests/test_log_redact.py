"""httpx request logs must not carry API keys from query strings (FRED, 2026-12-02)."""

from __future__ import annotations

import logging

import httpx

import opentrading_mcp  # noqa: F401  (installs the filter at import)
from opentrading_mcp.log_redact import QuerySecretFilter, mask_query_secrets


def test_mask_query_secrets_keeps_the_rest_of_the_url():
    url = (
        "https://api.stlouisfed.org/fred/series/observations?series_id=DFEDTARU"
        "&api_key=03e1abcdef&file_type=json&limit=5"
    )
    masked = mask_query_secrets(url)
    assert "03e1abcdef" not in masked
    assert "api_key=***" in masked
    assert "series_id=DFEDTARU" in masked and "limit=5" in masked
    assert mask_query_secrets("https://x/a?symbol=FPT&from=2002") == "https://x/a?symbol=FPT&from=2002"
    assert "s3cr3t" not in mask_query_secrets("https://x/?apikey=s3cr3t")
    assert "tk" not in mask_query_secrets("https://x/?a=1&access_token=tk#f")


def test_httpx_logger_output_is_masked(caplog):
    assert any(isinstance(f, QuerySecretFilter) for f in logging.getLogger("httpx").filters)
    request = httpx.Request("GET", "https://api.stlouisfed.org/fred?series_id=X&api_key=SECRETKEY")
    with caplog.at_level(logging.INFO, logger="httpx"):
        # the call httpx makes in _client.py after each response
        logging.getLogger("httpx").info(
            'HTTP Request: %s %s "%s %d %s"', request.method, request.url, "HTTP/1.1", 200, "OK"
        )
    text = caplog.text
    assert "SECRETKEY" not in text
    assert "api_key=***" in text and "series_id=X" in text
