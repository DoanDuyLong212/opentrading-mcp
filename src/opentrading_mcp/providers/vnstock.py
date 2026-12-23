"""vnstock provider (gen 6: Market/Reference/Fundamental over Open API, source-explicit).

Gen 6 removed the gen-4 classes (Quote/Listing/Company/Finance/Trading) and the
implicit VCI/KBS/MSN sources: every call carries an explicit ``source`` and the
first non-empty frame wins across the chain below. Mapping notes live in
plans/vnstock-gen6-migration-2026-11-08.md; measured API notes in
plans/vnstock-gen6-api-notes-2026-11-08.md.
"""

from __future__ import annotations

import math
import os
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from typing import Any

from opentrading_mcp.failures import VENDOR_DISABLED_CODES
from opentrading_mcp.providers.circuit import guarded
from opentrading_mcp.providers.errors import ProviderBadData, ProviderUnavailable
from opentrading_mcp.providers.source_policy import disabled_sources, enabled
from opentrading_mcp.units import INDEX_SYMBOLS
from opentrading_mcp.vn_time import vn_now, vn_today

# Gen-6 source chains (first non-empty frame wins). The owner stopped using the
# fhsc and fmp keys on 2026-11-08, so ssi is primary and dnse the fallback;
# both return the same closes in the same units (equity, index and futures,
# measured live 2026-11-08). vnstock routes only fhsc/fmp/tcbs serve have an
# empty chain and fail as not configured: batch quote, company profile and
# insider trades. Statements and ratios come from Vietstock
# (providers/vietstock.py, providers/vs_ratios.py); the fhsc-only fa and
# cash-flow code was removed (#81, #82).
# Forex, gold and global indices moved to providers/yfinance.py (#78, #79);
# bank FX to providers/vn_public.py (#85).
# enabled() drops the sources this host cannot reach (dnse on Render, #118).
SRC_EQUITY = enabled("ssi", "dnse")
SRC_QUOTE: tuple[str, ...] = ()  # market.equity.quote: fhsc/tcbs only
SRC_TRADES = enabled("dnse")  # market.equity.trades: dnse/tcbs only
SRC_LISTING = enabled("ssi", "dnse")
SRC_INDEX = enabled("ssi", "dnse")
SRC_DERIV = enabled("ssi", "dnse")
SRC_CRYPTO = enabled("binance")
SRC_FUNDAMENTAL: tuple[str, ...] = ()  # fundamental.* and reference.company.*: fhsc only

# Every variable a source needs (vnstock's names). binance is keyless.
SOURCE_CREDENTIALS: dict[str, tuple[str, ...]] = {
    "ssi": ("SSI_API_KEY", "SSI_API_SECRET"),
    "dnse": ("DNSE_API_KEY", "DNSE_API_SECRET"),
    "binance": (),
}
SOURCE_CHAINS: dict[str, tuple[str, ...]] = {
    "equity": SRC_EQUITY,
    "index": SRC_INDEX,
    "listing": SRC_LISTING,
    "futures": SRC_DERIV,
    "trades": SRC_TRADES,
    "crypto": SRC_CRYPTO,
    "quote": SRC_QUOTE,
    "fundamental": SRC_FUNDAMENTAL,
}


def _alias_dnse_secret() -> None:
    """The project's own DNSE client (and Render) use ``DNSE_SECRET``; vnstock
    reads ``DNSE_API_SECRET``. Fill the vnstock name when it is unset, so one
    secret serves both. An explicit ``DNSE_API_SECRET`` always wins."""
    secret = os.environ.get("DNSE_SECRET", "").strip()
    if secret and not os.environ.get("DNSE_API_SECRET", "").strip():
        os.environ["DNSE_API_SECRET"] = secret


_alias_dnse_secret()


def _source_ready(source: str) -> bool:
    if source not in SOURCE_CREDENTIALS:
        return False
    return all(str(os.environ.get(var, "")).strip() for var in SOURCE_CREDENTIALS[source])


def _error_kind(exc: BaseException) -> str:
    """'disabled' / 'rate' / 'auth' / 'network' / 'error' for one source's failure
    (vnstock 6 class names and ``code`` strings, matched by name so no vnstock import
    is needed)."""
    names = {cls.__name__ for cls in type(exc).__mro__}
    code = str(getattr(exc, "code", "") or "")
    if code in VENDOR_DISABLED_CODES:
        return "disabled"
    if names & {"RateLimitedError", "RateLimitError"} or "RATE_LIMIT" in code:
        return "rate"
    # AccessDeniedError is an alias of AuthError in vnstock 6, so the class name seen
    # here is AuthError; VNSTOCK_AUTH_DEVICE_* is the account's device limit.
    if (
        names & {"CredentialError", "AccessDeniedError", "AuthError"}
        or "CREDENTIAL" in code
        or code.startswith("VNSTOCK_AUTH_DEVICE")
    ):
        return "auth"
    # vnstock-oapi's NetworkError (code VNSTOCK_SOURCE_NETWORK): the source never
    # answered, e.g. DNSE blocking the server's IP ("Hết thời gian chờ: ConnectTimeout").
    if "NetworkError" in names or code == "VNSTOCK_SOURCE_NETWORK":
        return "network"
    return "error"


def _network_reason(errors: list[tuple[str, BaseException]]) -> str:
    """upstream_timeout when a source timed out, otherwise upstream_down."""
    from opentrading_mcp.failures import UPSTREAM_DOWN, UPSTREAM_TIMEOUT

    for _, exc in errors:
        seen: BaseException | None = exc
        for _ in range(5):
            if seen is None:
                break
            names = {cls.__name__ for cls in type(seen).__mro__}
            text = str(seen)
            if any("Timeout" in n for n in names) or "Timeout" in text or "thời gian chờ" in text:
                return UPSTREAM_TIMEOUT
            seen = seen.__cause__
    return UPSTREAM_DOWN


def _source_error_text(exc: BaseException) -> str:
    """One source's failure for a chain message. A vendor refusal keeps its code and
    its whole message (the migration URL): a 160-character cut once left only
    "https://vnstocks.com/onb" and dropped the code."""
    code = str(getattr(exc, "code", "") or "")
    if code in VENDOR_DISABLED_CODES:
        message = str(getattr(exc, "message", "") or exc)
        return f"{code}: {message}"[:400]
    return str(exc)[:160]


def _chain_error(
    label: str, errors: list[tuple[str, BaseException]], empty: list[str]
) -> ProviderUnavailable:
    """One error for a whole source chain: every source's outcome, plus a
    machine-readable ``reason`` (#83) — a rate limit anywhere wins, then
    'every source lacks its keys'."""
    from opentrading_mcp.failures import NOT_CONFIGURED, UPSTREAM_RATE_LIMITED, VENDOR_DISABLED
    from opentrading_mcp.providers.errors import ProviderNoData
    from opentrading_mcp.tools.shared import RATE_LIMITED

    if not errors and not empty:
        off = ", ".join(sorted(disabled_sources()))
        why = f"{off} switched off here by MCP_DISABLED_SOURCES" if off else "fhsc/fmp discontinued"
        return ProviderUnavailable(
            f"no source configured for {label} ({why})", reason=NOT_CONFIGURED
        )
    parts = [f"{src}: {_source_error_text(exc)}" for src, exc in errors]
    parts += [f"{src}: empty" for src in empty]
    detail = "; ".join(parts)
    kinds = {_error_kind(exc) for _, exc in errors}
    if "disabled" in kinds:
        # The installed vnstock release is refused: the server needs an upgrade, so
        # this wins over everything else in the chain.
        return ProviderUnavailable(
            f"vnstock release refused by the vendor, server needs a vnstock upgrade: "
            f"{label} ({detail})",
            reason=VENDOR_DISABLED,
        )
    if "rate" in kinds:
        return ProviderUnavailable(
            f"{RATE_LIMITED}: {label} ({detail})", reason=UPSTREAM_RATE_LIMITED
        )
    if kinds == {"auth"} and not empty:
        return ProviderUnavailable(
            f"no data for {label}: source keys not set or rejected ({detail})",
            reason=NOT_CONFIGURED,
        )
    if kinds == {"network"}:
        # Every failing source never answered: an outage, not an unknown failure.
        return ProviderUnavailable(
            f"no data for {label} ({detail})", reason=_network_reason(errors)
        )
    if empty and not errors:
        return ProviderNoData(f"no data for {label} ({detail})")
    return ProviderUnavailable(f"no data for {label} ({detail})")


def _fetch_frame(fetchers: list[tuple[str, Any]], label: str) -> Any:
    """Try ``(source, callable)`` pairs in order; return the first non-empty frame.

    Keeps every source's outcome: a missing key on one source must not hide a
    rate limit on another (the error and its ``reason`` cover the whole chain).
    """
    errors: list[tuple[str, BaseException]] = []
    empty: list[str] = []
    for source, call in fetchers:
        try:
            candidate = call()
        except Exception as exc:
            errors.append((source, exc))
            continue
        if candidate is None:
            empty.append(source)
            continue
        try:
            if len(candidate) == 0:
                empty.append(source)
                continue
        except TypeError:
            pass  # frame without __len__ — trust it and let the caller parse
        return candidate
    raise _chain_error(label, errors, empty)


def _rewrap(exc: Exception, message: str) -> ProviderUnavailable:
    """Add caller context to a chain error without losing its reason or its class
    (a ProviderNoData must stay one, or the circuit breaker counts it)."""
    from opentrading_mcp.providers.errors import ProviderNoData

    cls = ProviderNoData if isinstance(exc, ProviderNoData) else ProviderUnavailable
    return cls(
        f"{message}: {exc}",
        reason=getattr(exc, "reason", None),
        retry_after_s=getattr(exc, "retry_after_s", None),
    )


def _no_source(route: str) -> ProviderUnavailable:
    """A vnstock route whose only sources were fhsc/fmp/tcbs (discontinued)."""
    from opentrading_mcp.failures import NOT_CONFIGURED

    return ProviderUnavailable(
        f"vnstock {route}: no source configured (only fhsc/fmp/tcbs serve it; "
        "fhsc and fmp were discontinued)",
        reason=NOT_CONFIGURED,
    )


def ensure_api_key() -> str:
    """Gen-6: per-source Open API keys decide availability — no runtime
    registration call exists. "keyed" when at least one keyed source of a
    chain (ssi, dnse) has every variable it needs. Never raises.
    """
    return "keyed" if any(_source_ready(s) for s in ("ssi", "dnse")) else "anonymous"


def quota_info() -> dict[str, Any]:
    """Source-key report for source_status (never raises): per source whether
    every variable is set, and per route chain which sources can answer — an
    empty list means that route has no usable source (#87)."""
    try:
        sources = {name: _source_ready(name) for name in SOURCE_CREDENTIALS}
        chains = {
            route: [s for s in chain if sources.get(s)] for route, chain in SOURCE_CHAINS.items()
        }
        keyed = any(sources[s] for s in ("ssi", "dnse"))
        return {
            "tier": "source-keyed" if keyed else "anonymous",
            "sources": sources,
            "chains": chains,
            "discontinued": ["fhsc", "fmp"],
            "disabled_here": sorted(disabled_sources()),
        }
    except Exception as exc:
        return {"tier": "unknown", "note": str(exc)[:100]}


def _instant(value: Any) -> float | None:
    """Seconds since the epoch for a row time: ISO text (offset or naive Vietnam time),
    datetime/date, or an epoch number in seconds or milliseconds; a bare time of day
    gives seconds since midnight (only comparable within one session). None when unknown.
    Comparing the text instead (#92) misorders epochs and mixed offsets."""
    from zoneinfo import ZoneInfo

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        return float(value) / 1000.0 if abs(value) >= 1e11 else float(value)
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime(value.year, value.month, value.day)
    if not isinstance(value, datetime):
        text = str(value).strip()
        if not text:
            return None
        try:
            value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            try:
                return _instant(float(text))
            except ValueError:
                pass
            try:  # a time of day alone (one session's trades): seconds since midnight
                clock = dt_time.fromisoformat(text)
            except ValueError:
                return None
            return float(clock.hour * 3600 + clock.minute * 60 + clock.second)
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo("Asia/Ho_Chi_Minh"))
    return float(value.timestamp())


def _by_time(rows: list[dict[str, Any]], key: str = "time", *, newest_first: bool = False
             ) -> list[dict[str, Any]]:
    """Rows in time order; rows whose time cannot be read go last, in their original order."""
    def sort_key(row: dict[str, Any]) -> tuple[int, float]:
        at = _instant(row.get(key))
        if at is None:
            return (1, 0.0)
        return (0, -at if newest_first else at)

    return sorted(rows, key=sort_key)


def _ascending_by_time(rows: list[dict[str, Any]], key: str = "time") -> list[dict[str, Any]]:
    """Chronological order for frame rows. Gen-6 profiles flip row order between
    functions; consumers (market_timing rows[-1], corp.py closes[-1]) assume
    ascending, so every raw ohlcv path normalizes here."""
    return _by_time(rows, key)


def _candle_day(value: Any) -> str:
    """ISO date of a candle. vnstock keeps the date in a ``time`` column under a RangeIndex,
    so the index alone gave "15", "16", ... and models wrote "T-15" instead of dates."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return text


def _candle_fetchers(symbol: str, **ohlcv_kwargs: Any) -> list[tuple[str, Any]]:
    """Source fetchers for daily candles — index codes ride the index group.

    ``units.INDEX_SYMBOLS`` is the one index list (it also drives the points
    unit label). The equity group answers for an index code too, but in
    thousand-dong scaling (VN100 1764.3 → 1.76, measured 2026-11-08), so a
    code missing from the set silently returns numbers 1000x too small.
    """
    from vnstock import Market

    symbol = symbol.strip().upper()
    if symbol in INDEX_SYMBOLS:
        return [
            (
                source,
                (lambda source=source: Market(source).index(symbol).ohlcv(**ohlcv_kwargs)),
            )
            for source in SRC_INDEX
        ]
    return [
        (
            source,
            (lambda source=source: Market(source).equity(symbol).ohlcv(**ohlcv_kwargs)),
        )
        for source in SRC_EQUITY
    ]


@guarded("vnstock")
def quote_history(symbol: str, days: int = 365, interval: str = "1D") -> list[dict[str, Any]]:
    """Daily/weekly/monthly candles; interval 1D|1W|1M. Gen-6 Market().equity().ohlcv."""
    try:
        from vnstock import Market  # noqa: F401 — presence check before building fetchers
    except ImportError as exc:
        raise ProviderUnavailable("vnstock not installed") from exc
    symbol = symbol.upper()
    iv = interval.strip().upper()
    if iv not in ("1D", "1W", "1M"):
        raise ProviderBadData(f"unknown interval {interval!r} (1D|1W|1M)")
    span = max(days, 5) + 30
    if iv == "1D":
        # `days` counts candles. A year has ~250 sessions in ~365 calendar days, plus Tet
        # and other holidays, so 1.5x calendar days + 30 always covers the count.
        span = int(max(days, 5) * 1.5) + 30
    elif iv == "1W":
        span = span * 7 + 40
    elif iv == "1M":
        span = span * 31 + 60
    today = vn_today()
    end = today.isoformat()
    start = (today - timedelta(days=span)).isoformat()
    frame = _fetch_frame(
        _candle_fetchers(symbol, start=start, end=end, interval=iv),
        f"candles {symbol}",
    )
    try:
        rows: list[dict[str, Any]] = []
        for row in _records(frame):
            close = float(row.get("close", 0))
            if not math.isfinite(close) or close <= 0:
                # A period with no session (the Tet week on 1W) comes back as a NaN row;
                # one NaN poisons every rolling indicator for the next N bars.
                continue
            rows.append(
                {
                    "t": _candle_day(row.get("time")),
                    "o": float(row.get("open", 0)),
                    "h": float(row.get("high", 0)),
                    "l": float(row.get("low", 0)),
                    "c": close,
                    "v": float(row.get("volume", 0)),
                }
            )
        # Gen-6 sources may return newest-first; the rolling indicators and the
        # `rows[-days:]` window below both assume chronological order.
        rows.sort(key=lambda r: r["t"])
    except Exception as exc:
        raise ProviderBadData(f"malformed vnstock frame for {symbol}") from exc
    if iv == "1D":
        rows = _with_today_history(symbol, rows)
    return rows[-max(days, 1) :]


# Own breaker: cycle refresh fetches ~150 symbols through here, and a batch run
# hitting a rate limit must not open the breaker every interactive tool shares.
@guarded("vnstock-batch")
def candles_range(symbol: str, start: str, end: str, interval: str = "1D") -> list[dict[str, Any]]:
    """Daily candles for an explicit date range, ascending by day (cycle refresh)."""
    try:
        from vnstock import Market  # noqa: F401 — presence check before building fetchers
    except ImportError as exc:
        raise ProviderUnavailable("vnstock not installed") from exc
    frame = _fetch_frame(
        _candle_fetchers(symbol, start=start, end=end, interval=interval),
        f"candles {symbol}",
    )
    rows: list[dict[str, Any]] = []
    for row in _records(frame):
        t = _candle_day(row.get("time"))
        if len(t) != 10 or t[4] != "-":
            raise ProviderBadData(f"bad candle time {t!r} for {symbol}")
        try:
            close = float(row.get("close", 0) or 0)
            if not math.isfinite(close) or close <= 0:
                # A no-session row (Tet week on 1W) is NaN here too: one NaN row
                # poisons the cycle statistics the same way it poisons indicators.
                continue
            rows.append(
                {
                    "t": t,
                    "o": float(row.get("open", 0) or 0),
                    "h": float(row.get("high", 0) or 0),
                    "l": float(row.get("low", 0) or 0),
                    "c": close,
                    "v": float(row.get("volume", 0) or 0),
                }
            )
        except (TypeError, ValueError) as exc:
            raise ProviderBadData(f"malformed candle for {symbol}: {exc}") from exc
    rows.sort(key=lambda r: r["t"])
    return rows


@guarded("dnse-board")
def equity_quote_batch(symbols: list[str]) -> list[dict[str, Any]]:
    """Batch quotes, sub-batched in 10s with per-chunk timeouts (P22: full-VN30
    single batch hangs from some networks — partial results beat a hang).

    vnstock 6 serves the board only from fhsc/tcbs (no key), so rows come from
    the project's DNSE client (providers/dnse_board.py, #84) in the v4 board
    shape; ``SRC_QUOTE`` re-enables a vnstock source if one ever has a key."""
    syms = [str(s).upper() for s in symbols or []]
    if not syms:
        return []

    def _one(chunk: list[str]) -> list[dict[str, Any]]:
        if not SRC_QUOTE:
            from opentrading_mcp.providers import dnse_board

            return dnse_board.quote_rows(chunk)
        try:
            from vnstock import Market

            frame = Market(SRC_QUOTE[0]).equity.quote(symbols=chunk)
        except Exception as exc:
            raise ProviderUnavailable(f"vnstock batch quote failed: {exc}") from exc
        try:
            records = frame.to_dict(orient="records")
        except Exception:
            records = []
        return [{str(k): record[k] for k in record} for record in records]

    out: list[dict[str, Any]] = []
    missing: list[str] = []
    first_error: Exception | None = None
    chunks = [syms[i : i + 10] for i in range(0, len(syms), 10)]
    # NOTE: P05 fix — a module-level shared pool (max 3 workers) bounds the
    # total number of live vnstock threads process-wide: a hung chunk thread
    # occupies one slot and degrades later batches to `missing` instead of
    # accumulating unbounded zombie threads (OOM → 502). The wait budget is a
    # single 45s TOTAL for the whole batch (matches the historical hang-return
    # contract), not 45s per chunk.
    pool = _shared_batch_pool(len(chunks))
    deadline = time.monotonic() + _VN_BATCH_WAIT_SECONDS
    futs: dict[Any, list[str]] = {}  # Future -> its chunk
    try:
        for chunk in chunks:
            # A shared executor alone has an unbounded queue. Admit at most
            # three physical legs, including work retained after caller timeout.
            if not _admit_chunk(list(futs), deadline):
                missing.extend(chunk)
                continue
            try:
                fut = pool.submit(_one, chunk)
            except BaseException:
                _VN_BATCH_SLOTS.release()
                raise
            fut.add_done_callback(lambda _f: _VN_BATCH_SLOTS.release())
            futs[fut] = chunk
        for fut, chunk in futs.items():
            remaining = max(0.0, deadline - time.monotonic())
            try:
                out.extend(fut.result(timeout=remaining))
            except Exception as exc:
                missing.extend(chunk)
                first_error = first_error or exc
    finally:
        # Cancel work that never started; running work retains its admission
        # until its Future completes. No expired requests run after recovery.
        for fut in futs:
            fut.cancel()
    if missing and not [r for r in out if "_missing" not in r]:
        # Keep the reason (missing DNSE keys → not_configured) for the envelope.
        raise ProviderUnavailable(
            f"batch quote failed for {len(set(missing))} symbols"
            + (f": {first_error}" if first_error else ""),
            reason=getattr(first_error, "reason", None),
        )
    if missing:
        out.append({"_missing": sorted(set(missing))})
    return out


def _admit_chunk(own: list[Any], deadline: float) -> bool:
    """Take a batch slot for the next chunk. Wait only for slots THIS batch's own
    running legs will free, and only inside its budget: a batch of more than three
    chunks (market_movers HOSE: 60 symbols) used to drop chunks 4+ to ``missing``
    at once, while a batch blocked by hung legs of earlier calls still fails fast
    (the P05 contract)."""
    while True:
        if _VN_BATCH_SLOTS.acquire(timeout=0.05):
            return True
        if time.monotonic() >= deadline:
            return False
        if all(f.done() for f in own):
            # Our legs are done (their release callback may still be running):
            # one last short try, then the slots belong to someone else.
            return _VN_BATCH_SLOTS.acquire(timeout=0.05)


_VN_BATCH_POOL: ThreadPoolExecutor | None = None
_VN_BATCH_POOL_LOCK = threading.Lock()
_VN_BATCH_SLOTS = threading.BoundedSemaphore(3)
_VN_BATCH_WAIT_SECONDS = 45.0


def _shared_batch_pool(min_workers: int) -> ThreadPoolExecutor:
    """P05: one process-wide bounded pool for vnstock batch legs. Hung legs
    occupy a worker but can never multiply across calls; the hard bound keeps
    live thread count ≤ 3 no matter how many batches time out."""
    global _VN_BATCH_POOL
    with _VN_BATCH_POOL_LOCK:
        if _VN_BATCH_POOL is None:
            _VN_BATCH_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="vnstock-batch")
        return _VN_BATCH_POOL


def board_source(rows: list[dict[str, Any]]) -> tuple[str, str | None]:
    """Envelope ``source`` and warning for board rows: DNSE rows, or reduced ssi rows
    while DNSE is unreachable from the server (#118)."""
    reduced = [r for r in rows if isinstance(r, dict) and r.get("source") == "ssi-fallback"]
    if not reduced:
        return "dnse-rest", None
    source = "ssi-fallback" if len(reduced) == len(rows) else "dnse-rest"
    return source, (
        f"{len(reduced)}/{len(rows)} rows are reduced ssi rows (DNSE unreachable, #118): "
        "no ceiling/floor, depth or foreign flows; change is vs the previous close "
        "(off on ex-rights days)"
    )


def split_batch(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """Split equity_quote_batch rows into (real quotes, missing symbols)."""
    quotes = [r for r in rows if isinstance(r, dict) and "_missing" not in r]
    missing: list[str] = []
    for r in rows:
        if isinstance(r, dict) and isinstance(r.get("_missing"), list):
            missing.extend(str(s) for s in r["_missing"])
    return quotes, sorted(set(missing))


_TRADES_PAGE_SIZE = 1000


# Own breaker: trades come only from dnse, which blocks the Render IP (#118). Its
# timeouts must not open the shared "vnstock" breaker that candles/index/futures use.
@guarded("vnstock-trades")
def equity_trades(
    symbol: str,
    limit: int = 20,
    board: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
) -> list[dict[str, Any]]:
    """Intraday trades. Gen 6 has no ``board`` param (silently dropped);
    ``from_date``/``to_date`` map to v6 ``start``/``end``; ``limit`` defaults to
    100 upstream when omitted."""
    del board  # gen-6 trades has no board filter
    try:
        from vnstock import Market
    except ImportError as exc:
        raise ProviderUnavailable("vnstock not installed") from exc
    try:
        # dnse pages through the WHOLE session whatever `limit` is, using it as the
        # page size, capped at 500 pages: limit=3 made 500 requests and still cut
        # the day short (measured 2026-11-08: FPT 16,181 trades; page 1000 → 0.9s,
        # page 3 → 3.8s and truncated). Ask for big pages, then slice locally.
        kwargs: dict[str, Any] = {"limit": max(int(limit), _TRADES_PAGE_SIZE)}
        if from_date is not None:
            kwargs["start"] = from_date
        if to_date is not None:
            kwargs["end"] = to_date
        def _tagged(source: str) -> Any:
            frame = Market(source).equity(symbol.upper()).trades(**kwargs)
            if frame is not None and hasattr(frame, "attrs"):
                frame.attrs["ot_source"] = source
            return frame

        frame = _fetch_frame(
            [(source, (lambda source=source: _tagged(source))) for source in SRC_TRADES],
            f"trades {symbol}",
        )
    except ProviderUnavailable as exc:
        raise _rewrap(exc, f"vnstock trades failed: {symbol}") from exc
    rows = _by_time(_records(frame), newest_first=True)
    lot = _TRADE_LOT.get(str(getattr(frame, "attrs", {}).get("ot_source", "")), 1)
    if lot != 1:
        for row in rows:
            for key in ("volume", "accumulated_volume"):
                if isinstance(row.get(key), (int, float)):
                    row[key] = row[key] * lot
    return rows[: max(limit, 1)]


# dnse trades count lots of 10 shares: the 2026-11-06 FPT session sums to 1,216,220
# while the session traded 12,162,200 shares (v4 and the DNSE board agree on the
# latter). Scale to shares so vn_trades means the same as before gen 6.
_TRADE_LOT = {"dnse": 10}


# The symbol list changes a few times a year; symbol_lookup used to fetch all ~1,600
# rows on every call. Cached per process; the lock makes concurrent cold calls share
# one fetch instead of each running it.
_LISTING_TTL = 6 * 3600.0
_listing: tuple[float, list[dict[str, str]]] | None = None
_listing_lock = threading.Lock()
# After a failed fetch, callers queued on the lock fail fast for a few seconds instead
# of each repeating the fetch in turn.
_listing_failed_until = 0.0


def listing_symbols(limit: int | None = None) -> list[dict[str, str]]:
    global _listing, _listing_failed_until
    with _listing_lock:
        if _listing is None or time.monotonic() - _listing[0] > _LISTING_TTL:
            if time.monotonic() < _listing_failed_until:
                raise ProviderUnavailable("vnstock listing failed (retry shortly)")
            try:
                _listing = (time.monotonic(), _fetch_listing())
            except Exception:
                _listing_failed_until = time.monotonic() + 10.0
                raise
        rows = _listing[1]
    if limit is not None:
        rows = rows[: max(int(limit), 1)]
    return list(rows)


@guarded("vnstock")
def _fetch_listing() -> list[dict[str, str]]:
    try:
        from vnstock import Reference
    except ImportError as exc:
        raise ProviderUnavailable("vnstock not installed") from exc
    last: Exception | None = None
    for source in SRC_LISTING:
        try:
            frame = Reference(source).equity.list()
            rows = frame.to_dict(orient="records")
            if rows:
                return [
                    {
                        "symbol": str(r.get("symbol", "")),
                        "name": str(r.get("organ_name", r.get("name", ""))),
                    }
                    for r in rows
                ]
        except Exception as exc:
            last = exc
            continue
    if last is not None and _error_kind(last) == "disabled":
        # A vendor-refused release: keep the reason so the breaker skips it (#120).
        from opentrading_mcp.failures import VENDOR_DISABLED

        raise ProviderUnavailable(
            f"vnstock listing failed: {_source_error_text(last)}", reason=VENDOR_DISABLED
        ) from last
    raise ProviderUnavailable("vnstock listing failed") from last


def _records(frame: Any) -> list[dict[str, Any]]:
    """Frame rows as dicts. Gen-6 frames carry tz-aware ``pd.Timestamp`` times,
    which ``json.dumps`` (cache store, envelopes) cannot encode: datetimes become
    ISO strings here, once, for every route."""
    try:
        rows = frame.to_dict(orient="records")
    except Exception:
        return []
    return [
        {str(k): (v.isoformat() if isinstance(v, (datetime, date)) else v) for k, v in r.items()}
        for r in rows
    ]


def _clean(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Make provider rows JSON-safe: NaN/NaT/None -> None, exotic scalars -> str."""
    import math

    clean: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {}
        for key, val in row.items():
            try:
                if val is None:
                    item[key] = None
                elif isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
                    item[key] = None
                elif isinstance(val, (str, int, bool)):
                    item[key] = val
                elif isinstance(val, float):
                    item[key] = val
                else:
                    text = str(val)
                    item[key] = None if text in ("NaT", "nan", "None", "") else text
            except Exception:
                item[key] = None
        clean.append(item)
    return clean


# --- intraday bars in date windows -------------------------------------------------
# One vnstock call pages through its whole lookback one page after another, and ssi sends
# every bar older than a few sessions twice (identical rows, checked 2026-12-23), so 5000
# one-minute bars took 12 pages and ~6 s, almost all of it waiting. Windows of whole days
# are fetched three at a time instead, newest first, and only as far back as needed.
_SESSION_BARS = {"1m": 225, "3m": 75, "5m": 45, "15m": 15}  # bars a full session has, at least
_WINDOW_BARS = 900  # per window: at most two ssi pages (1000 rows each) with the repeats
_WINDOW_WORKERS = 3  # shared by all calls: bounds memory, and stays under ssi's 10 requests/s
_WINDOW_POOL = ThreadPoolExecutor(max_workers=_WINDOW_WORKERS, thread_name_prefix="bars")


def _weekdays_back(last: date, count: int) -> date:
    """The day that starts a window of ``count`` weekdays ending on ``last``."""
    day = last
    while True:
        if day.weekday() < 5:
            count -= 1
            if count <= 0:
                return day
        day -= timedelta(days=1)


def _recent_intraday(
    ohlcv: Callable[..., Any], count: int, interval: str
) -> list[dict[str, Any]]:
    """The newest ``count`` bars, ascending. ``ohlcv(start=, end=, interval=)`` reads one window.

    Any failed window fails the call: a hole in the middle must not look like an answer.
    """
    per_day = _SESSION_BARS[interval]
    minutes = int(interval[:-1])
    last = _vn_today()
    # vnstock's own lookback for count_back: never read further back than one call did.
    floor = last - timedelta(days=math.ceil(count * (minutes / 270 * 1.6)) + 7)
    span = max(_WINDOW_BARS // per_day, 1)
    want = math.ceil(count / per_day) + 1  # weekdays; one more for a session still running
    rows: list[dict[str, Any]] = []
    while last >= floor and len(rows) < count:
        windows: list[tuple[date, date]] = []
        while want > 0 and last >= floor:
            first = max(_weekdays_back(last, min(span, want)), floor)
            windows.append((first, last))
            want -= span
            last = first - timedelta(days=1)
        jobs = [
            _WINDOW_POOL.submit(
                ohlcv, start=first.isoformat(), end=end.isoformat(), interval=interval
            )
            for first, end in windows
        ]
        try:
            for job, (first, end) in zip(jobs, windows, strict=True):
                try:
                    frame = job.result()
                except Exception as exc:
                    kind = _error_kind(exc)
                    if kind != "auth":
                        # A 429 on another window is the reason to report: it tells the
                        # client to wait, a timeout beside it does not.
                        ended = [j.exception() for j in jobs if j.done() and not j.cancelled()]
                        for other in ended:
                            if kind != "rate" and other and _error_kind(other) == "rate":
                                raise other from exc
                        raise
                    # ssi allows one session per key: windows that lose it together can
                    # clear each other's new token, so read this one again, alone.
                    frame = ohlcv(
                        start=first.isoformat(), end=end.isoformat(), interval=interval
                    )
                part = [] if frame is None else _records(frame)
                if not part and frame is not None and len(frame):
                    raise ProviderBadData("unreadable intraday window")
                rows.extend(part)
        finally:
            for job in jobs:
                job.cancel()
        want = span * _WINDOW_WORKERS  # holidays or a thinly traded symbol: go further back
    return _ascending_by_time(rows)[-count:]


def _bars(
    chain: tuple[str, ...],
    asset: Callable[[str], Any],
    count: int,
    interval: str,
    label: str,
    *,
    windowed: bool = True,
) -> list[dict[str, Any]]:
    """Newest ``count`` bars, ascending, from the first source of ``chain`` that has any.
    ``asset(source)`` is the vnstock object whose ``ohlcv`` is called."""

    def fetch(source: str) -> Any:
        if windowed and interval in _SESSION_BARS and count > 0:
            return _recent_intraday(
                lambda **window: asset(source).ohlcv(**window), count, interval
            )
        return asset(source).ohlcv(count_back=count, interval=interval)

    frame = _fetch_frame([(source, (lambda s=source: fetch(s))) for source in chain], label)
    return frame if isinstance(frame, list) else _ascending_by_time(_records(frame))


@guarded("vnstock")
def index_ohlcv(
    symbol: str = "VNINDEX", count: int = 100, interval: str = "1D"
) -> list[dict[str, Any]]:
    try:
        from vnstock import Market
    except ImportError as exc:
        raise ProviderUnavailable("vnstock not installed") from exc
    try:
        rows = _bars(
            SRC_INDEX,
            lambda source: Market(source).index(symbol.upper()),
            count,
            interval,
            f"index bars {symbol}",
        )
    except ProviderUnavailable as exc:
        raise _rewrap(exc, f"vnstock index ohlcv failed: {symbol}") from exc
    if not rows:
        raise ProviderUnavailable(f"no index bars for {symbol}")
    if interval.strip().upper() == "1D":
        rows = _with_today_bars(symbol, rows)[-max(count, 1) :]
    return rows


@guarded("vnstock")
def equity_ohlcv(symbol: str, count: int = 100, interval: str = "1D") -> list[dict[str, Any]]:
    if symbol.strip().upper() in INDEX_SYMBOLS:
        # The equity group would answer in thousand-dong scaling (VN100 → 1.76).
        raise ProviderBadData(
            f"{symbol.strip().upper()} is an index code: use vn_index_ohlcv (points)"
        )
    try:
        from vnstock import Market
    except ImportError as exc:
        raise ProviderUnavailable("vnstock not installed") from exc
    try:
        rows = _bars(
            SRC_EQUITY,
            lambda source: Market(source).equity(symbol.upper()),
            count,
            interval,
            f"equity bars {symbol}",
        )
    except ProviderUnavailable as exc:
        raise _rewrap(exc, f"vnstock equity ohlcv failed: {symbol}") from exc
    if not rows:
        raise ProviderUnavailable(f"no equity bars for {symbol}")
    if interval.strip().upper() == "1D":
        rows = _with_today_bars(symbol, rows)[-max(count, 1) :]
    return rows


@guarded("vnstock")
def futures_ohlcv(
    symbol: str = "VN30F1M", count: int = 100, interval: str = "1D"
) -> list[dict[str, Any]]:
    try:
        from vnstock import Market
    except ImportError as exc:
        raise ProviderUnavailable("vnstock not installed") from exc
    try:
        rows = _bars(
            SRC_DERIV,
            lambda source: Market(source).futures(symbol.upper()),
            count,
            interval,
            f"futures bars {symbol}",
            # A dated contract (VN30F2612) has a life, and vnstock refuses a window outside
            # it: only the continuous codes (VN30F1M, VN30F2Q) are read in windows.
            windowed=re.fullmatch(r".+F\d[MQ]", symbol.strip().upper()) is not None,
        )
    except ProviderUnavailable as exc:
        raise _rewrap(exc, f"vnstock futures ohlcv failed: {symbol}") from exc
    if not rows:
        raise ProviderUnavailable(f"no futures bars for {symbol}")
    return rows


@guarded("vnstock")
def crypto_ohlv(symbol: str = "BTCUSDT", count: int = 30) -> list[dict[str, Any]]:
    try:
        from vnstock import Market
    except ImportError as exc:
        raise ProviderUnavailable("vnstock not installed") from exc
    try:
        frame = _fetch_frame(
            [
                (
                    source,
                    (
                        lambda source=source: (
                            Market(source)
                            .crypto(symbol.upper())
                            .ohlcv(count_back=count, interval="1D")
                        )
                    ),
                )
                for source in SRC_CRYPTO
            ],
            f"crypto bars {symbol}",
        )
    except ProviderUnavailable as exc:
        raise _rewrap(exc, f"vnstock crypto failed: {symbol}") from exc
    return _ascending_by_time(_records(frame))


_EXCHANGE_KEYS = ("exchange", "san", "floor", "exchangecode", "exchange_code")


@guarded("vnstock")
def reference_equity(
    exchange: str = "HOSE", by: str = "exchange", key: str | None = None
) -> list[dict[str, Any]]:
    """Listing by exchange, index group or ICB industry, over the SRC_LISTING chain (#88).

    Every mode walks the chain through ``_fetch_frame`` (reasons survive, a failed
    source is not retried with another method). ``by="group"``: members of an index
    basket (``key`` or ``exchange``, e.g. VN30). ``by="industry"``: gen 6's
    ``list_by_industry`` has no industry argument — it returns the exchange with
    ``icb_code``/``icb_name``, so ``key`` filters on those (code exact, name
    substring). The exchange is passed upstream instead of pulling the whole market.
    """
    try:
        from vnstock import Reference
    except ImportError as exc:
        raise ProviderUnavailable("vnstock not installed") from exc
    query = exchange.strip().upper()
    venue = query if query in ("HOSE", "HNX", "UPCOM") else None

    def _chain(call: Any, label: str) -> list[dict[str, Any]]:
        try:
            frame = _fetch_frame(
                [(source, (lambda source=source: call(Reference(source).equity)))
                 for source in SRC_LISTING],
                label,
            )
        except ProviderUnavailable as exc:
            raise _rewrap(exc, "vnstock reference failed") from exc
        return _records(frame)

    if by == "group":
        group = (key or exchange).strip()
        return _chain(lambda eq: eq.list_by_group(group), f"group {group}")
    if by == "industry":
        rows = _chain(lambda eq: eq.list_by_industry(exchange=venue), f"industries {query}")
        if key:
            want = key.strip().lower()
            rows = [
                r for r in rows
                if str(r.get("icb_code", "")).strip().lower() == want
                or want in str(r.get("icb_name", "")).strip().lower()
            ]
        return rows
    rows = _chain(lambda eq: eq.list_by_exchange(exchange=venue), f"exchange {query}")
    if query not in ("ALL", ""):
        lowered_keys = {k.lower(): k for r in rows for k in r}
        hit_key = next((lowered_keys[k] for k in _EXCHANGE_KEYS if k in lowered_keys), None)
        if hit_key is None:
            # Fail-closed: never return unfiltered rows on schema drift.
            # The vn_reference tool maps ProviderBadData → unavailable envelope
            # with a warning, instead of silently returning the whole market.
            raise ProviderBadData(
                "reference frame has no exchange key; refusing unfiltered fallback"
            )
        rows = [r for r in rows if str(r.get(hit_key, "")).strip().upper() == query]
    return [{**r, "exchange": str(r.get("exchange") or exchange.upper()).upper()} for r in rows]


@guarded("vnstock")
def company_info(symbol: str, detail: bool = False) -> dict[str, Any]:
    try:
        from vnstock import Reference
    except ImportError as exc:
        raise ProviderUnavailable("vnstock not installed") from exc
    if not SRC_FUNDAMENTAL:
        raise _no_source("company profile")
    try:
        client = Reference(SRC_FUNDAMENTAL[0]).company(symbol.upper())
        info = client.info()
    except Exception as exc:
        raise ProviderUnavailable(f"vnstock company failed: {symbol}") from exc
    try:
        rows = info.to_dict(orient="records")
        data: dict[str, Any] = {"symbol": symbol.upper(), "info": rows[0] if rows else {}}
    except Exception:
        return {"symbol": symbol.upper(), "info": str(info)[:2000]}
    if not detail:
        return data
    for key, method in (("shareholders", "shareholders"), ("officers", "officers")):
        try:
            data[key] = _records(getattr(client, method)())
        except Exception:
            continue
    return data


@guarded("vnstock")
def insider_trading(symbol: str, limit: int = 10) -> list[dict[str, Any]]:
    try:
        from vnstock import Reference
    except ImportError as exc:
        raise ProviderUnavailable("vnstock not installed") from exc
    if not SRC_FUNDAMENTAL:
        raise _no_source("insider trading")
    frame = None
    for source in SRC_FUNDAMENTAL:
        try:
            candidate = Reference(source).company(symbol.upper()).insider_trading()
            if candidate is not None:
                frame = candidate
                break
        except Exception:
            continue
    if frame is None:
        raise ProviderUnavailable(f"vnstock insider failed: {symbol}")
    rows = _records(frame)
    return rows[: max(limit, 1)]


@guarded("vnstock")
def corp_events(symbol: str, limit: int = 20) -> list[dict[str, Any]]:
    """Corporate actions (cash dividends, share issues), newest ex-right date first
    (events_calendar.events_for sorts them).

    With no keyed per-symbol source (fhsc dropped), rows come from the ssi
    market-wide events calendar, cached per year (providers/events_calendar.py,
    owner decision Q1): this year and last year.
    """
    if not SRC_FUNDAMENTAL:
        from opentrading_mcp.providers import events_calendar

        return events_calendar.events_for(symbol, limit)
    try:
        from vnstock import Reference
    except ImportError as exc:
        raise ProviderUnavailable("vnstock not installed") from exc
    frame = None
    for source in SRC_FUNDAMENTAL:
        try:
            candidate = Reference(source).company(symbol.upper()).events()
            if candidate is not None and len(candidate) > 0:
                frame = candidate
                break
        except Exception:
            continue
    if frame is None or len(frame) == 0:
        raise ProviderUnavailable(f"vnstock events failed: {symbol}")
    return _clean(_records(frame))[: max(limit, 1)]


# --- Q4 (owner decision 2026-11-09): today's daily bar during the session ---------
# vnstock 4 returned today's running daily bar during the session; the gen-6 ssi and
# dnse daily routes publish today's bar only after the session (checked 2026-11-09
# 09:31 with end=today, end=tomorrow and no end, for FPT and VNINDEX). The bar is
# built from today's 1m bars on the same source chain (FPT/PVS/SHS 1m on ssi matched
# the DNSE board's open/high/low/close and accumulated volume to the share), so it
# works for stocks and indices alike, and is flagged ``partial``.
_PARTIAL_TTL_S = 60.0
_partial_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
_partial_lock = threading.Lock()


def _vn_now() -> datetime:
    return vn_now()


def _vn_today() -> date:
    return _vn_now().date()


def _today_partial_bar(symbol: str) -> dict[str, Any] | None:
    """Today's O/H/L/C/V from today's 1m bars, or None (weekend, holiday, before the
    first match, no source). Never raises: the daily answer must not depend on it."""
    sym = symbol.upper()
    today = _vn_today()
    if today.weekday() >= 5:
        return None
    clock = _vn_now()
    if clock.date() == today and clock.time() < dt_time(9, 0):
        return None  # HOSE opens at 09:00: no bar exists yet, so no request
    key = f"{sym}|{today.isoformat()}"
    now = time.monotonic()
    with _partial_lock:
        hit = _partial_cache.get(key)
        if hit is not None and now - hit[0] <= _PARTIAL_TTL_S:
            return hit[1]
    bar: dict[str, Any] | None = None
    try:
        day = today.isoformat()
        frame = _fetch_frame(
            _candle_fetchers(sym, start=day, end=day, interval="1m"), f"1m candles {sym}"
        )
        rows = [r for r in _records(frame) if _candle_day(r.get("time")) == day]
        rows.sort(key=lambda r: str(r.get("time")))
        closes = [float(r["close"]) for r in rows if _finite_positive(r.get("close"))]
        if rows and closes:
            bar = {
                "day": day,
                "open": float(rows[0]["open"]),
                "high": max(float(r["high"]) for r in rows),
                "low": min(float(r["low"]) for r in rows),
                "close": closes[-1],
                "volume": sum(float(r.get("volume") or 0) for r in rows),
                "last_bar": str(rows[-1].get("time")),
            }
    except Exception:
        bar = None
    with _partial_lock:
        _partial_cache[key] = (now, bar)
    return bar


def _finite_positive(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0


_PARTIAL_NOTE = "today's session so far, built from 1m bars (daily bar not published yet)"


def _with_today_history(symbol: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """quote_history rows (t/o/h/l/c/v) + today's partial bar when it is missing."""
    if rows and str(rows[-1].get("t")) >= _vn_today().isoformat():
        return rows
    bar = _today_partial_bar(symbol)
    if bar is None:
        return rows
    return [*rows, {"t": bar["day"], "o": bar["open"], "h": bar["high"], "l": bar["low"],
                    "c": bar["close"], "v": bar["volume"], "partial": True,
                    "partial_note": _PARTIAL_NOTE}]


def _with_today_bars(symbol: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """equity/index ohlcv rows (time/open/.../volume) + today's partial bar."""
    today = _vn_today().isoformat()
    if rows and _candle_day(rows[-1].get("time")) >= today:
        return rows
    bar = _today_partial_bar(symbol)
    if bar is None:
        return rows
    return [*rows, {"time": f"{today}T07:00:00+07:00", "open": bar["open"],
                    "high": bar["high"], "low": bar["low"], "close": bar["close"],
                    "volume": bar["volume"], "partial": True, "partial_note": _PARTIAL_NOTE}]


# Fallback only: the basket is rebalanced twice a year, and the hard-coded list
# had drifted 8/30 symbols (BCM, BVH, NAB, NVL, PJB, PLX, PNJ, TPB out; BSR, MCH,
# SHB, SSB, TCX, VIB, VPL, VRE in) by 2026-11-09. vn30_symbols() reads the live
# basket; this copy is the ssi basket of that date.
VN30 = [
    "ACB", "BID", "BSR", "CTG", "FPT", "GAS", "GVR", "HDB", "HPG", "LPB",
    "MBB", "MCH", "MSN", "MWG", "SAB", "SHB", "SSB", "SSI", "STB", "TCB",
    "TCX", "VCB", "VHM", "VIB", "VIC", "VJC", "VNM", "VPB", "VPL", "VRE",
]
_VN30_TTL = 24 * 3600.0
_vn30_cache: tuple[float, list[str]] | None = None
_vn30_lock = threading.Lock()


def vn30_symbols() -> list[str]:
    """The live VN30 basket (Reference(src).equity.list_by_group("VN30") over the
    listing chain), cached 24 h; falls back to ``VN30`` when no source answers.
    Blocking: call it from a worker thread."""
    global _vn30_cache
    with _vn30_lock:
        if _vn30_cache is not None and time.monotonic() - _vn30_cache[0] < _VN30_TTL:
            return list(_vn30_cache[1])
    try:
        from vnstock import Reference
    except ImportError:
        return list(VN30)
    for source in SRC_LISTING:
        try:
            rows = _records(Reference(source).equity.list_by_group("VN30"))
        except Exception:
            continue
        symbols = sorted({str(r.get("symbol", "")).upper() for r in rows if r.get("symbol")})
        if len(symbols) >= 25:  # a partial answer is worse than the dated fallback
            with _vn30_lock:
                _vn30_cache = (time.monotonic(), symbols)
            return list(symbols)
    return list(VN30)


def quote_batch_or_vn30(symbols: list[str] | None = None) -> list[dict[str, Any]]:
    """``equity_quote_batch`` for ``symbols``, or for the live VN30 basket when
    none are given (resolved inside the worker thread, not on the event loop)."""
    return equity_quote_batch(list(symbols) if symbols else vn30_symbols())
