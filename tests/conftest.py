from __future__ import annotations

from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from substratum.models import Account, Base


@pytest_asyncio.fixture
async def session():
    """A fresh in-memory database per test, so the suite needs no live server."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


@pytest_asyncio.fixture
async def account(session) -> Account:
    acct = Account(email_address="mireaulf@gmail.com", display_name="F")
    session.add(acct)
    await session.flush()
    return acct


@pytest_asyncio.fixture
async def other_account(session) -> Account:
    acct = Account(email_address="someone.else@example.com", display_name="Other")
    session.add(acct)
    await session.flush()
    return acct


@pytest.fixture
def now() -> datetime:
    return datetime(2026, 8, 20, 12, 0, tzinfo=UTC)
