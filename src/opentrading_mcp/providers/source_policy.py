"""Data sources this host must not try, because it cannot reach them.

DNSE drops connections from Render (#118): a source chain that fell through to it waited
out vnstock's 10 s connect timeout, about 23% of all tool time in the week to 2026-12-23.
"""

from __future__ import annotations

import os


def disabled_sources() -> frozenset[str]:
    """``MCP_DISABLED_SOURCES`` (comma list, may be empty). When it is not set, DNSE is off
    on Render, which sets ``RENDER`` itself, and everything is on elsewhere."""
    raw = os.environ.get("MCP_DISABLED_SOURCES")
    if raw is None:
        raw = "dnse" if os.environ.get("RENDER") else ""
    return frozenset(name.strip().lower() for name in raw.split(",") if name.strip())


def enabled(*sources: str) -> tuple[str, ...]:
    """``sources`` in order, without the disabled ones."""
    off = disabled_sources()
    return tuple(source for source in sources if source not in off)
