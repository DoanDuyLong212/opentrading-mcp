"""Crypto tools: Binance spot + derivatives, public REST, no key (P6)."""

from __future__ import annotations

import functools
from typing import Any

from mcp.server.fastmcp import FastMCP

from opentrading_mcp.cache import TTL_SECONDS
from opentrading_mcp.providers import binance as bn_p
from opentrading_mcp.providers.errors import ProviderBadData, ProviderUnavailable
from opentrading_mcp.schemas import make_envelope
from opentrading_mcp.tools.shared import (
    READ_ONLY_OPEN,
    AnyContext,
    cache_lookup,
    cache_store,
    run_blocking,
)


def register_crypto_tools(server: FastMCP) -> list[dict[str, Any]]:
    @server.tool(annotations=READ_ONLY_OPEN)
    async def crypto_spot(symbols: list[str], ctx: AnyContext | None = None) -> dict[str, Any]:
        """Binance spot 24h tickers. Use for crypto price and volume reads.

        symbols: up to 10, any of BTCUSDT / BTC/USDT / btc-usdt spellings.
        """
        fp = f"{symbols}"
        hit = await cache_lookup("crypto_spot", fp)
        if hit is not None:
            return hit
        if ctx is not None:
            await ctx.log("info", f"crypto_spot {symbols}")
        capped = symbols[:10]
        warnings = (
            [f"capped 10 symbols, {len(symbols) - 10} dropped"] if len(symbols) > 10 else []
        )
        try:
            tickers = await run_blocking(
                functools.partial(bn_p.spot_board, capped),
                "crypto_spot",
                timeout_secs=30.0,
            )
        except (ProviderUnavailable, ProviderBadData) as exc:
            return make_envelope(
                {"tool": "crypto_spot"},
                source="unavailable",
                warnings=[str(exc)],
                availability="unavailable",
            )
        # F09/F11 completeness contract: every requested symbol must appear in
        # the output or be listed as missing — partial results are explicit.
        returned = {str(t.get("symbol", "")).upper() for t in tickers if isinstance(t, dict)}
        requested = {s.strip().upper() for s in capped if str(s).strip()}
        missing = sorted(requested - returned)
        if missing:
            warnings.append(
                f"no observation for {len(missing)}/{len(requested)} requested: "
                f"{', '.join(missing)}"
            )
        identity_degraded = [
            str(t.get("symbol")) for t in tickers
            if isinstance(t, dict) and t.get("identity_exact") is False
        ]
        if identity_degraded:
            warnings.append(
                "CoinGecko fallback returned USD reference prices, not exact pair quotes for: "
                + ", ".join(identity_degraded)
            )
        return await cache_store(
            "crypto_spot", fp, TTL_SECONDS["market"],  # 24/7 asset: fixed 60s, not HOSE hours
            {"tickers": tickers, "requested": sorted(requested), "missing": missing},
            source="binance", warnings=warnings or None,
            availability="partial" if (missing or identity_degraded) and tickers else None,
        )

    @server.tool(annotations=READ_ONLY_OPEN)
    async def crypto_derivs(symbols: list[str], ctx: AnyContext | None = None) -> dict[str, Any]:
        """Binance futures funding, OI and long/short ratios. Use for leverage reads.

        symbols: up to 5 perpetual symbols (BTCUSDT ...). Rows carry per-symbol
        error instead of failing the batch when one symbol is delisted.
        """
        fp = f"{symbols}"
        hit = await cache_lookup("crypto_derivs", fp)
        if hit is not None:
            return hit
        if ctx is not None:
            await ctx.log("info", f"crypto_derivs {symbols}")
        capped = symbols[:5]
        warnings = (
            [f"capped 5 symbols, {len(symbols) - 5} dropped"] if len(symbols) > 5 else []
        )
        try:
            derivs = await run_blocking(
                functools.partial(bn_p.derivs_board, capped),
                "crypto_derivs",
                timeout_secs=60.0,
            )
        except (ProviderUnavailable, ProviderBadData) as exc:
            return make_envelope(
                {"tool": "crypto_derivs"},
                source="unavailable",
                warnings=[str(exc)],
                availability="unavailable",
            )
        failed = [r for r in derivs if isinstance(r, dict) and r.get("error")]
        if derivs and len(failed) == len(derivs):
            why = f"binance futures unreachable: {str(failed[0]['error'])[:160]}"
            # every symbol failed (e.g. Binance answers 418/451 to a blocked host IP): say so
            # instead of an "available" envelope full of errors, and do not cache it for an hour
            return make_envelope(
                {"tool": "crypto_derivs", "derivs": derivs},
                source="unavailable",
                warnings=[*warnings, why],
                availability="unavailable",
            )
        if failed:
            warnings.append(f"{len(failed)}/{len(derivs)} symbols failed")
        return await cache_store(
            "crypto_derivs", fp, TTL_SECONDS["hour"],
            {"derivs": derivs}, source="binance-futures", warnings=warnings or None
        )

    return [
        {"name": "crypto_spot"},
        {"name": "crypto_derivs"},
    ]
