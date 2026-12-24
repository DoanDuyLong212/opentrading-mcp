"""DNSE provider: signed REST (HTTPS-signature port, stdlib only) + WS snapshot reader.

REST signing mirrors the official DNSE SDK / Trading_Agents usage:
  Date: <rfc1123 GMT>
  X-Signature: Signature keyId="<key>",algorithm="hmac-sha256",
               headers="(request-target) date",signature="<base64url-quoted>",
               nonce="<hex>"
  x-api-key: <key>
  version: 2026-05-07
Signature string: "(request-target): get <path>\\ndate: <date>[\\nnonce: <nonce>]".
HMAC-SHA256 over it with the API secret, base64, URL-quote.

WS live snapshots are written by the worker (loops.dnse_ws_loop); the tools
here only read the shared Redis keys, so web + worker stay decoupled.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
from datetime import UTC, datetime
from typing import Any
from urllib import parse
from uuid import uuid4

import httpx

from opentrading_mcp.providers.circuit import guarded
from opentrading_mcp.providers.errors import (
    ProviderAuthMissing,
    ProviderBadData,
    ProviderUnavailable,
)
from opentrading_mcp.providers.pool import shared_client
from opentrading_mcp.providers.source_policy import disabled_sources

BASE = "https://openapi.dnse.com.vn"
WS_URL = "wss://ws-openapi.dnse.com.vn/v1/stream?encoding=json"
API_VERSION = "2026-05-07"


def _creds() -> tuple[str, str]:
    key = os.environ.get("DNSE_API_KEY", "").strip()
    secret = os.environ.get("DNSE_SECRET", "").strip()
    if not key or not secret:
        raise ProviderAuthMissing("DNSE_API_KEY/DNSE_SECRET are not set")
    return key, secret


def build_signature(
    secret: str, method: str, path: str, date_value: str, nonce: str | None = None
) -> tuple[str, str]:
    headers = "(request-target) date"
    text = f"(request-target): {method.lower()} {path}\ndate: {date_value}"
    if nonce:
        text += f"\nnonce: {nonce}"
    mac = hmac.new(secret.encode(), text.encode(), hashlib.sha256)
    return headers, parse.quote(base64.b64encode(mac.digest()).decode(), safe="")


def signed_headers(method: str, path: str) -> dict[str, str]:
    key, secret = _creds()
    date_value = datetime.now(UTC).strftime("%a, %d %b %Y %H:%M:%S %z")
    nonce = uuid4().hex
    _, signature = build_signature(secret, method, path, date_value, nonce)
    return {
        "Date": date_value,
        "X-Signature": (
            f'Signature keyId="{key}",algorithm="hmac-sha256",'
            f'headers="(request-target) date",signature="{signature}",nonce="{nonce}"'
        ),
        "x-api-key": key,
        "version": API_VERSION,
    }


# #118: Render (Singapore) cannot open a connection to openapi.dnse.com.vn; each try
# waits the full 20 s timeout. After one failed CONNECT, every DNSE call fails at once
# for this long instead of tying up the (single, free-plan) instance again. Only a real
# connect failure arms it: a read timeout means DNSE answered the connection, and the
# fast failure below never re-arms it, so DNSE is tried again when the window ends.
CONNECT_DOWN_FOR_S = 300.0
# Opening the connection is quick wherever DNSE is reachable (well under 1 s from VN), so
# a refused/unrouted host fails after this many seconds instead of the whole request
# timeout: the first board/valuation call after each down window took ~21 s on Render.
# Reading the answer keeps the caller's full timeout.
CONNECT_TIMEOUT_S = 5.0
_connect_lock = threading.Lock()
_connect_down_until = 0.0


def _connect_down_left() -> float:
    with _connect_lock:
        return max(_connect_down_until - time.monotonic(), 0.0)


def _mark_connect_down() -> None:
    global _connect_down_until
    with _connect_lock:
        _connect_down_until = time.monotonic() + CONNECT_DOWN_FOR_S


@guarded("dnse")
def _get(path: str, params: dict[str, Any] | None = None, timeout: int = 20) -> Any:
    try:
        headers = signed_headers("get", path)
    except ProviderAuthMissing:
        raise
    if "dnse" in disabled_sources():
        # "dnse unreachable" keeps dnse_board's ssi fallback working (_unreachable)
        raise ProviderUnavailable(
            f"dnse unreachable: {path} (switched off here: MCP_DISABLED_SOURCES)",
            reason="upstream_down",
        )
    left = _connect_down_left()
    if left > 0:
        # "dnse unreachable" keeps dnse_board's ssi fallback working (_unreachable)
        raise ProviderUnavailable(
            f"dnse unreachable: {path} (could not connect recently; next try in {int(left)} s)",
            reason="upstream_down",
            retry_after_s=int(left) + 1,
        )
    try:
        response = shared_client().get(
            f"{BASE}{path}",
            headers=headers,
            params=params,
            timeout=httpx.Timeout(timeout, connect=min(CONNECT_TIMEOUT_S, timeout)),
        )
    except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
        _mark_connect_down()
        if isinstance(exc, httpx.TimeoutException):
            raise ProviderUnavailable(f"dnse timeout: {path}") from exc
        raise ProviderUnavailable(f"dnse unreachable: {path}") from exc
    except httpx.TimeoutException as exc:
        raise ProviderUnavailable(f"dnse timeout: {path}") from exc
    except httpx.HTTPError as exc:
        raise ProviderUnavailable(f"dnse unreachable: {path}") from exc
    if response.status_code == 401:
        raise ProviderAuthMissing("dnse rejected api key")
    try:
        return response.json()
    except ValueError as exc:
        raise ProviderBadData(f"dnse bad json: {path}") from exc


def ohlc_history(
    symbol: str = "VN30F1M",
    bar_type: str = "derivative",
    resolution: int = 15,
    from_date: str = "2018-08-01",
    page_size: int = 10000,
    to_date: str | None = None,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "type": bar_type,
        "symbol": symbol,
        "resolution": resolution,
        "from": from_date,
        "pageSize": page_size,
    }
    if to_date:
        params["to"] = to_date
    body = _get("/price/ohlc", params)
    if isinstance(body, dict) and isinstance(body.get("t"), list):
        keys = ("t", "o", "h", "l", "c", "v")
        cols = [body.get(k, []) for k in keys]
        width = min(len(c) for c in cols)
        return [{k: cols[i][n] for i, k in enumerate(keys)} for n in range(width)]
    rows = body.get("data") or body.get("ohlc") or []
    if isinstance(rows, list):
        return [
            {
                "t": r.get("t"),
                "o": r.get("o"),
                "h": r.get("h"),
                "l": r.get("l"),
                "c": r.get("c"),
                "v": r.get("v"),
            }
            for r in rows
            if isinstance(r, dict)
        ]
    return []


def latest_trade(symbols: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for symbol in symbols:
        body = _get(f"/price/{symbol}/trades/latest")
        if isinstance(body, dict):
            out.append({"symbol": symbol, **body})
    return out


def orderbook(symbol: str, depth: int = 3) -> dict[str, Any]:
    """Main-board depth. DNSE answers ``{"quotes": [{boardId, bid: [...], offer: [...]}]}``;
    the old reader looked for top-level ``bids``/``asks`` and always returned empty
    sides. Parsing and units live in ``dnse_board.order_book``."""
    from opentrading_mcp.providers.dnse_board import order_book

    sym = symbol.strip().upper()
    book = order_book(_get(f"/price/{sym}/quotes/latest"), depth)
    if book is None:
        raise ProviderUnavailable(
            f"no DNSE order book for {sym} (futures use the contract code, e.g. 41I1GB000)"
        )
    return {"symbol": sym, **book}


def _coerce_foreign(body: Any) -> Any:
    """Reject DNSE errorCode payloads (e.g. range limits on foreign-trading)."""
    if isinstance(body, dict) and "errorCode" in body:
        code = body.get("errorCode")
        msg = body.get("message")
        raise ProviderBadData(f"dnse foreign-trading error {code}: {msg}")
    return body


def foreign_rest(symbol: str) -> dict[str, Any]:
    body = _get(f"/price/{symbol}/foreign-trading")
    if not body:
        raise ProviderUnavailable(f"no foreign data for {symbol}")
    return {"symbol": symbol, "foreign": _coerce_foreign(body)}


def working_dates() -> Any:
    return _get("/market/working-dates")


def ws_snapshot(symbols: list[str]) -> dict[str, Any]:
    from opentrading_mcp.providers.store import cache_get

    data: dict[str, Any] = {}
    for symbol in symbols:
        hit = cache_get(f"mcp:market:dnse_ws_snapshot:{symbol}")
        if hit is not None:
            data[symbol] = json.loads(hit)
    if not data:
        raise ProviderUnavailable("ws worker has not published yet")
    return data


# Issue #38: WS chỉ subscribe `foreign.*.json` cho các symbol này (trùng
# SYMBOLS_OHLC), nên foreign flow từ WS KHÔNG PHẢI dòng ngoại toàn thị trường.
# Mọi payload foreign phải gắn scope này để không bị đọc nhầm.
WS_FOREIGN_SCOPE = ["VN30F1M"]


def ws_foreign_snapshot() -> dict[str, Any]:
    """Foreign flow từ cache WS + scope thật của nó (issue #38).

    Worker publish key riêng `mcp:market:dnse_ws_foreign` — không ghép foreign
    vào index snapshot nữa. Raises ProviderUnavailable khi worker chưa publish.
    """
    from opentrading_mcp.providers.store import cache_get

    hit = cache_get("mcp:market:dnse_ws_foreign")
    if hit is None:
        raise ProviderUnavailable("ws foreign worker has not published yet")
    return json.loads(hit)


def build_ws_auth(api_key: str, api_secret: str, timestamp: int, nonce: str) -> dict[str, Any]:
    message = f"{api_key}:{timestamp}:{nonce}"
    signature = hmac.new(api_secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return {
        "action": "auth",
        "api_key": api_key,
        "signature": signature,
        "timestamp": timestamp,
        "nonce": nonce,
    }


def build_ws_subscribe(channel: str, symbols: list[str]) -> dict[str, Any]:
    return {"action": "subscribe", "channels": [{"name": channel, "symbols": symbols}]}
