"""MCP_DISABLED_SOURCES: a source this host cannot reach is skipped, not waited for (#118)."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime

import pytest

from opentrading_mcp.providers import dnse, source_policy
from opentrading_mcp.providers import vnstock as vn_p
from opentrading_mcp.providers.errors import ProviderUnavailable
from opentrading_mcp.vn_time import VN_TZ


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("MCP_DISABLED_SOURCES", raising=False)
    monkeypatch.delenv("RENDER", raising=False)


def test_nothing_is_disabled_by_default():
    assert source_policy.disabled_sources() == frozenset()


def test_render_disables_dnse_unless_the_variable_says_otherwise(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    assert source_policy.disabled_sources() == {"dnse"}
    monkeypatch.setenv("MCP_DISABLED_SOURCES", "")
    assert source_policy.disabled_sources() == frozenset()


def test_the_variable_takes_a_comma_list(monkeypatch):
    monkeypatch.setenv("MCP_DISABLED_SOURCES", " DNSE, binance ,")
    assert source_policy.disabled_sources() == {"dnse", "binance"}


def test_chains_lose_the_disabled_source():
    code = (
        "from opentrading_mcp.providers import vnstock as v; "
        "print(v.SRC_INDEX, v.SRC_EQUITY, v.SRC_DERIV, v.SRC_LISTING, v.SRC_TRADES)"
    )
    env = {**os.environ, "RENDER": "true"}
    out = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
    )
    assert out.stdout.split("\n")[0] == "('ssi',) ('ssi',) ('ssi',) ('ssi',) ()"


def test_an_emptied_chain_says_why(monkeypatch):
    monkeypatch.setenv("MCP_DISABLED_SOURCES", "dnse")
    with pytest.raises(ProviderUnavailable, match="MCP_DISABLED_SOURCES") as exc:
        vn_p._fetch_frame([], "trades FPT")
    assert exc.value.reason == "not_configured"


def test_the_dnse_client_does_not_connect_when_disabled(monkeypatch):
    monkeypatch.setenv("MCP_DISABLED_SOURCES", "dnse")
    monkeypatch.setenv("DNSE_API_KEY", "k")
    monkeypatch.setenv("DNSE_SECRET", "s")

    def no_network():
        raise AssertionError("a request was attempted")

    monkeypatch.setattr(dnse, "shared_client", no_network)
    # "dnse unreachable" keeps dnse_board's ssi fallback working
    with pytest.raises(ProviderUnavailable, match="dnse unreachable"):
        dnse._get.__wrapped__("/price/FPT/quotes/latest")


@pytest.mark.parametrize(
    "clock,fetched", [((8, 31), False), ((8, 59), False), ((9, 0), True), ((14, 0), True)]
)
def test_no_partial_bar_request_before_the_market_opens(monkeypatch, clock, fetched):
    calls = []
    now = datetime(2026, 12, 22, *clock, tzinfo=VN_TZ)
    monkeypatch.setattr(vn_p, "_vn_now", lambda: now)
    monkeypatch.setattr(vn_p, "_vn_today", lambda: now.date())
    monkeypatch.setattr(vn_p, "_partial_cache", {})
    monkeypatch.setattr(vn_p, "_candle_fetchers", lambda *a, **k: calls.append(a) or [])
    assert vn_p._today_partial_bar("FPT") is None
    assert bool(calls) is fetched
