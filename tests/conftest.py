"""Shared fixtures.

DESIGN DECISION: one in-memory SQLite database PER TEST, built fresh from the
ORM metadata and disposed after. Tests never share state, never depend on
execution order, and never need cleanup code — a failing test leaves nothing
behind for the next one to trip on. The cost (rebuilding a tiny schema each
test) is milliseconds; the payoff is that any test can be run alone, in any
order, forever. This fixture lives in conftest.py so every test module gets
it by name without cross-test-file imports (which ruff rightly flags as
fixture shadowing, F811 — how it originally ended up here).
"""

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.db import Base


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()
