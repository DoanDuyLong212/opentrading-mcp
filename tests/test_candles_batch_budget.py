"""market_candles_batch: candle budget per call + the cache key it reads back.

2026-12-02: a 30-symbol call with days≈5000 OOM-killed the 512 MiB free instance twice.
"""

from __future__ import annotations

from typing import Any

from opentrading_mcp.server import create_server, register_preset
from opentrading_mcp.tools.market import MAX_BATCH_CANDLES


def _tool_fn(name: str):
    server = create_server("market")
    register_preset(server, "market")
    tool = server._tool_manager.get_tool(name)
    assert tool is not None
    return tool.fn


def _fake(calls: list[tuple[str, int]]):
    def fake_history(symbol: str, days: int = 30, *_: Any, **__: Any) -> list[dict[str, Any]]:
        calls.append((symbol, days))
        return [
            {"t": f"2026-01-{(i % 28) + 1:02d}", "o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": 1.0}
            for i in range(days)
        ]

    return fake_history


async def test_large_batch_is_trimmed_to_the_budget(monkeypatch):
    from opentrading_mcp.providers import vnstock as vn_p

    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(vn_p, "quote_history", _fake(calls))
    symbols = [f"B{i}" for i in range(30)]
    env = await _tool_fn("market_candles_batch")(symbols=symbols, days=5000)

    per_symbol = MAX_BATCH_CANDLES // 30
    assert {d for _, d in calls} == {per_symbol}
    bars = sum(len(s["candles"]) for s in env["data"]["series"])
    assert bars <= MAX_BATCH_CANDLES
    assert len(env["data"]["series"]) == 30
    assert any(f"days 5000 → {per_symbol}" in w for w in env["warnings"])


async def test_summary_and_small_batches_are_untouched(monkeypatch):
    from opentrading_mcp.providers import vnstock as vn_p

    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(vn_p, "quote_history", _fake(calls))
    fn = _tool_fn("market_candles_batch")

    env = await fn(symbols=[f"S{i}" for i in range(30)], days=5000, summary=True)
    assert {d for _, d in calls} == {5000}
    assert not any("candles per call" in w for w in env["warnings"])

    calls.clear()
    env = await fn(symbols=["VIC", "VHM", "VRE", "VPL"], days=64)
    assert {d for _, d in calls} == {64}
    assert not any("candles per call" in w for w in env["warnings"])


async def test_second_identical_call_is_served_from_cache(monkeypatch):
    from opentrading_mcp.providers import vnstock as vn_p

    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(vn_p, "quote_history", _fake(calls))
    fn = _tool_fn("market_candles_batch")

    first = await fn(symbols=["CACHEA", "CACHEB"], days=7)
    assert len(calls) == 2
    second = await fn(symbols=["CACHEA", "CACHEB"], days=7)
    assert len(calls) == 2, "the stored batch was not read back"
    assert second["data"] == first["data"]
    assert second["provenance"].get("cached") is True
