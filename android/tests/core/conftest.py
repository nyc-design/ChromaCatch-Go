from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

# Make core_fakes importable without a tests package (tests/server is owned by the app agent).
sys.path.insert(0, str(Path(__file__).parent))

from core_fakes import FakeBridgeServer  # noqa: E402


@pytest.fixture
async def bridge_server() -> AsyncIterator[FakeBridgeServer]:
    server = await FakeBridgeServer().start()
    try:
        yield server
    finally:
        await server.close()
