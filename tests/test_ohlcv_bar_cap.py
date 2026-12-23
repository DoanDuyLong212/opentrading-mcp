"""OHLCV tools: at most MAX_BARS bars per call.

2026-12-23: vn_futures_ohlcv and vn_index_ohlcv with ~60000 one-minute bars OOM-killed the
512 MiB instance (plans/oom-hotfix-2026-12-23.md).
"""

from __future__ import annotations

import pytest

from opentrading_mcp.providers import vnstock as vn_p
from opentrading_mcp.server import create_server, register_preset
from opentrading_mcp.tools.shared import MAX_BARS, clamp_bars

CASES = [  # tool, provider function, bar-count parameter
    ("vn_futures_ohlcv", "futures_ohlcv", "count"),
    ("vn_index_ohlcv", "index_ohlcv", "count"),
    ("vn_equity_ohlcv", "equity_ohlcv", "count"),
    ("vn_crypto_ohlcv", "crypto_ohlv", "count"),
    ("vn_quote_history", "quote_history", "days"),
]


def _tool(name):
    server = create_server("all")
    register_preset(server, "all")
    return server._tool_manager.get_tool(name).fn


def _fake(seen):
    def fetch(symbol, n, *rest, **kw):
        seen.append((n, *rest))
        return [{"time": "2026-12-01", "t": "2026-12-01", "close": 1.0, "c": 1.0}]

    return fetch


def test_clamp_bars():
    assert clamp_bars(5_000, "count") == (5_000, [])
    n, warnings = clamp_bars(60_000, "count")
    assert n == MAX_BARS == 5_000
    assert warnings[0].startswith("count 60000 → 5000")


@pytest.mark.parametrize("tool,provider,arg", CASES)
@pytest.mark.parametrize("summary", [False, True])
async def test_oversized_call_is_trimmed_and_says_so(monkeypatch, tool, provider, arg, summary):
    seen = []
    monkeypatch.setattr(vn_p, provider, _fake(seen))
    call = {"symbol": f"T{int(summary)}{provider}", arg: 60_000, "summary": summary}
    first = await _tool(tool)(**call)
    again = await _tool(tool)(**call)
    assert [s[0] for s in seen] == [5_000]  # the second call is a cache hit
    for env in (first, again):
        assert any("60000 → 5000" in w for w in env["warnings"])


async def test_interval_case_is_kept(monkeypatch):
    seen = []
    monkeypatch.setattr(vn_p, "quote_history", _fake(seen))
    await _tool("vn_quote_history")(symbol="CASEM", days=60_000, interval="1M")
    assert seen == [(5_000, "1M")]
