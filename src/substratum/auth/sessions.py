"""Server-side web sessions.

Stored rather than stateless so that sign-out and revocation take effect at
once instead of waiting out a cookie's lifetime.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Account, Session

COOKIE_NAME = "substratum_session"
SESSION_TTL = timedelta(days=30)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def create_session(session: AsyncSession, account_id: int) -> Session:
    record = Session(
        id=secrets.token_urlsafe(32),
        account_id=account_id,
        expires_at=_utcnow() + SESSION_TTL,
    )
    session.add(record)
    await session.flush()
    return record


async def resolve_session(session: AsyncSession, session_id: str | None) -> Account | None:
    """Return the signed-in account, or None if there isn't a valid one."""
    if not session_id:
        return None

    record = await session.get(Session, session_id)
    if record is None:
        return None

    if _as_utc(record.expires_at) <= _utcnow():
        # Expired sessions are removed on sight rather than accumulating.
        await session.delete(record)
        return None

    return await session.get(Account, record.account_id)


async def destroy_session(session: AsyncSession, session_id: str | None) -> None:
    if session_id:
        await session.execute(delete(Session).where(Session.id == session_id))


async def purge_expired(session: AsyncSession) -> int:
    result = await session.execute(
        delete(Session).where(Session.expires_at <= _utcnow()).returning(Session.id)
    )
    return len(result.all())


async def sessions_for(session: AsyncSession, account_id: int) -> list[Session]:
    result = await session.execute(select(Session).where(Session.account_id == account_id))
    return list(result.scalars().all())
