"""Intraday bars: only the days needed, in windows fetched three at a time."""

from __future__ import annotations

import itertools
import sys
import threading
import time
import types
from datetime import date, datetime, timedelta

import pytest

from opentrading_mcp.providers import vnstock as vn_p
from opentrading_mcp.providers.errors import ProviderUnavailable
from opentrading_mcp.vn_time import VN_TZ

TODAY = date(2026, 12, 23)  # Wednesday


class _Frame:
    def __init__(self, rows):
        self._rows = rows

    def to_dict(self, orient="records"):
        return [dict(r) for r in self._rows]

    def __len__(self):
        return len(self._rows)


class _Upstream:
    """Fake Market: ``per_day`` one-minute bars on every weekday that is not a holiday."""

    def __init__(self, per_day=241, holidays=(), fail=None, delay=0.0):
        self.per_day, self.holidays, self.fail, self.delay = per_day, set(holidays), fail, delay
        self.windows: list[tuple[str, date, date]] = []
        self.live = self.most_live = 0
        self.lock = threading.Lock()

    def market(self, source=None, **_):
        def group(symbol):
            return types.SimpleNamespace(ohlcv=lambda **kw: self._ohlcv(source, **kw))

        return types.SimpleNamespace(index=group, equity=group, futures=group)

    def _ohlcv(self, source, *, start, end, interval):
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        with self.lock:
            self.windows.append((source, first, last))
            self.live += 1
            self.most_live = max(self.most_live, self.live)
        time.sleep(self.delay)
        with self.lock:
            self.live -= 1
        if self.fail is not None:
            self.fail(source, first, last)
        return _Frame(self.bars(first, last)[::-1])  # newest first, like ssi

    def bars(self, first, last):
        rows, day = [], first
        while day <= last:
            if day.weekday() < 5 and day not in self.holidays:
                opening = datetime(day.year, day.month, day.day, 9, tzinfo=VN_TZ)
                rows += [
                    {"time": opening + timedelta(minutes=i), "open": 1.0, "high": 1.0,
                     "low": 1.0, "close": float(i), "volume": 1}
                    for i in range(self.per_day)
                ]
            day += timedelta(days=1)
        return rows


@pytest.fixture
def upstream(monkeypatch):
    def install(**kw):
        up = _Upstream(**kw)
        monkeypatch.setitem(sys.modules, "vnstock", types.SimpleNamespace(Market=up.market))
        monkeypatch.setattr(vn_p, "_vn_today", lambda: TODAY)
        monkeypatch.setattr(vn_p, "SRC_DERIV", ("ssi", "dnse"))
        return up

    return install


def _futures(count, interval="1m"):
    return vn_p.futures_ohlcv.__wrapped__("VN30F1M", count, interval)


def _expected(up, count):
    rows = up.bars(TODAY - timedelta(days=60), TODAY)[-count:]
    return [r["time"].isoformat() for r in rows]


@pytest.mark.parametrize("count", [1, 100, 241, 242, 1000, 5000])
def test_the_newest_bars_in_order_without_gaps_or_repeats(upstream, count):
    up = upstream()
    assert [r["time"] for r in _futures(count)] == _expected(up, count)


def test_a_small_count_asks_for_two_days_only(upstream):
    up = upstream()
    _futures(100)
    assert up.windows == [("ssi", date(2026, 12, 22), TODAY)]


def test_windows_never_overlap_and_run_at_most_three_at_a_time(upstream):
    up = upstream(delay=0.03)
    _futures(5000)
    spans = sorted((a, b) for _, a, b in up.windows)
    assert all(b < c for (_, b), (c, _) in itertools.pairwise(spans))
    assert up.most_live == 3


def test_holidays_and_thin_symbols_go_further_back(upstream):
    up = upstream(holidays=[date(2026, 12, d) for d in (17, 18, 21, 22)])
    assert [r["time"] for r in _futures(400)] == _expected(up, 400)
    thin = upstream(per_day=20)
    assert [r["time"] for r in _futures(100)] == _expected(thin, 100)


def test_it_stops_at_the_old_lookback_when_there_is_not_enough(upstream):
    up = upstream(per_day=1)
    rows = _futures(5000)
    oldest = min(a for _, a, _ in up.windows)
    assert oldest == TODAY - timedelta(days=37)  # ceil(5000 * 1.6 / 270) + 7
    assert len(rows) == len(up.bars(oldest, TODAY))


def test_one_failed_window_is_not_a_silent_gap(upstream):
    def fail(source, first, last):
        if source == "ssi" and last < TODAY:
            raise RuntimeError("ssi window lost")

    up = upstream(fail=fail)
    assert [r["time"] for r in _futures(3000)] == _expected(up, 3000)
    assert {s for s, _, _ in up.windows} == {"ssi", "dnse"}  # the whole answer is dnse's

    def fail_all(source, first, last):
        raise RuntimeError("down")

    upstream(fail=fail_all)
    with pytest.raises(ProviderUnavailable, match="ssi: down"):
        _futures(3000)


def test_a_dated_contract_keeps_the_single_call(monkeypatch):
    # vnstock refuses a window outside the contract's life, so windows would fail the call
    seen = []

    def ohlcv(**kw):
        seen.append(kw)
        return _Frame([{"time": "2026-12-17T14:45:00+07:00", "close": 1.0}])

    group = lambda symbol: types.SimpleNamespace(ohlcv=ohlcv)  # noqa: E731
    market = lambda source: types.SimpleNamespace(futures=group)  # noqa: E731
    monkeypatch.setitem(sys.modules, "vnstock", types.SimpleNamespace(Market=market))
    assert len(vn_p.futures_ohlcv.__wrapped__("VN30F2612", 1000, "1m")) == 1
    assert seen == [{"count_back": 1000, "interval": "1m"}]


def test_a_window_refused_by_a_revoked_session_is_read_again(upstream):
    class AuthError(Exception):
        pass

    refused = []

    def fail(source, first, last):
        if last < TODAY and not refused:
            refused.append(source)
            raise AuthError("session revoked")

    up = upstream(fail=fail)
    assert [r["time"] for r in _futures(3000)] == _expected(up, 3000)
    assert {s for s, _, _ in up.windows} == {"ssi"}


def test_a_rate_limit_in_any_window_is_the_reported_reason(upstream):
    class RateLimitError(Exception):
        pass

    def fail(source, first, last):
        if last == TODAY:
            time.sleep(0.1)  # the newest window times out after the older one was refused
            raise RuntimeError("Hết thời gian chờ: ReadTimeout")
        raise RateLimitError("429")

    upstream(fail=fail)
    with pytest.raises(ProviderUnavailable) as exc:
        _futures(3000)
    assert exc.value.reason == "upstream_rate_limited"


# days = vnstock 6.0.0 _dates.lookback for 1m; its rounding adds a day at the first four
@pytest.mark.parametrize(
    "count,days", [(2025, 20), (3375, 28), (4050, 32), (4725, 36), (5000, 37)]
)
def test_the_oldest_day_is_the_one_vnstock_computes(upstream, count, days):
    up = upstream(per_day=1)
    _futures(count)
    assert min(a for _, a, _ in up.windows) == TODAY - timedelta(days=days)


def test_index_and_equity_use_the_same_windows(upstream):
    up = upstream()
    for fn in (vn_p.index_ohlcv, vn_p.equity_ohlcv):
        rows = fn.__wrapped__("VN30" if fn is vn_p.index_ohlcv else "FPT", 700, "1m")
        assert [r["time"] for r in rows] == _expected(up, 700)


# count=0: vnstock refuses it itself, as before
@pytest.mark.parametrize("interval,count", [("1D", 300), ("1M", 300), ("1H", 300), ("1m", 0)])
def test_other_calls_keep_the_single_request(monkeypatch, interval, count):
    seen = []

    def ohlcv(**kw):
        seen.append(kw)
        return _Frame([{"time": "2026-12-23T07:00:00+07:00", "close": 1.0}])

    group = lambda symbol: types.SimpleNamespace(ohlcv=ohlcv)  # noqa: E731
    market = lambda source: types.SimpleNamespace(futures=group)  # noqa: E731
    monkeypatch.setitem(sys.modules, "vnstock", types.SimpleNamespace(Market=market))
    _futures(count, interval)
    assert seen == [{"count_back": count, "interval": interval}]
