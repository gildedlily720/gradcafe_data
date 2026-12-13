"""Plain helpers shared by test modules (pytest puts this folder on sys.path)."""

from __future__ import annotations

import asyncio
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"


def run(coro):
    """Run a coroutine to completion on a fresh event loop (keeps tests free of async plugins)."""
    return asyncio.run(coro)


async def no_sleep(_seconds: float) -> None:
    """Drop-in for asyncio.sleep so pacing and backoff do not slow the tests down."""
    return None
