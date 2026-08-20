"""Account-scoped data access.

Every method here takes an ``account_id`` and filters on it.  Routes and the
pipeline go through this layer rather than issuing queries directly, so no call
site can quietly forget the tenant filter.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .models import (
    Account,
    AccountStatus,
    ActionItem,
    ActionItemTopic,
    AllowedEmail,
    IngestJob,
    ItemStatus,
    JobState,
    Message,
    NewsletterThread,
    SyncState,
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime | None) -> datetime | None:
    """Normalise to an aware UTC datetime.

    Postgres hands back tz-aware values, SQLite (used by the tests) hands back
    naive ones, and a naive value read from either would otherwise blow up any
    comparison.  Treat naive as UTC, which is what everything here stores.
    """
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


# --------------------------------------------------------------------------
# accounts
# --------------------------------------------------------------------------


async def get_account_by_email(session: AsyncSession, email: str) -> Account | None:
    result = await session.execute(
        select(Account).where(Account.email_address == email.lower())
    )
    return result.scalar_one_or_none()


async def get_account(session: AsyncSession, account_id: int) -> Account | None:
    return await session.get(Account, account_id)


async def upsert_account(session: AsyncSession, email: str, display_name: str | None) -> Account:
    account = await get_account_by_email(session, email)
    if account is None:
        account = Account(email_address=email.lower(), display_name=display_name)
        session.add(account)
        await session.flush()
    elif display_name and account.display_name != display_name:
        account.display_name = display_name
    return account


async def mark_needs_reauth(session: AsyncSession, account_id: int) -> None:
    """Called when a refresh fails.  Ingestion stops until the user reconnects."""
    account = await session.get(Account, account_id)
    if account is not None:
        account.status = AccountStatus.needs_reauth


async def is_email_allowed(session: AsyncSession, email: str) -> bool:
    result = await session.execute(
        select(AllowedEmail.id).where(AllowedEmail.email_address == email.lower())
    )
    return result.scalar_one_or_none() is not None


async def ensure_allowed(session: AsyncSession, emails: list[str]) -> None:
    """Seed the allowlist from configuration.  Idempotent."""
    for email in emails:
        if not await is_email_allowed(session, email):
            session.add(AllowedEmail(email_address=email.lower(), note="bootstrap"))


# --------------------------------------------------------------------------
# messages
# --------------------------------------------------------------------------


async def message_exists(session: AsyncSession, account_id: int, gmail_message_id: str) -> bool:
    """The dedupe check.  Cheap, and the unique constraint is the real guarantee."""
    result = await session.execute(
        select(Message.id).where(
            Message.account_id == account_id,
            Message.gmail_message_id == gmail_message_id,
        )
    )
    return result.scalar_one_or_none() is not None


async def existing_message_ids(
    session: AsyncSession, account_id: int, gmail_message_ids: list[str]
) -> set[str]:
    """Bulk dedupe, so a backfill does not issue one query per candidate."""
    if not gmail_message_ids:
        return set()
    result = await session.execute(
        select(Message.gmail_message_id).where(
            Message.account_id == account_id,
            Message.gmail_message_id.in_(gmail_message_ids),
        )
    )
    return set(result.scalars().all())


# --------------------------------------------------------------------------
# newsletters
# --------------------------------------------------------------------------


async def upsert_newsletter(
    session: AsyncSession,
    account_id: int,
    sender_key: str,
    sender_name: str | None,
    subject: str | None,
    thread_id: str | None,
    received_at: datetime,
    unread: bool,
) -> NewsletterThread:
    """Roll a newsletter issue into its sender's single persistent row."""
    result = await session.execute(
        select(NewsletterThread).where(
            NewsletterThread.account_id == account_id,
            NewsletterThread.sender_key == sender_key,
        )
    )
    thread = result.scalar_one_or_none()
    if thread is None:
        thread = NewsletterThread(
            account_id=account_id,
            sender_key=sender_key,
            sender_name=sender_name,
            message_count=0,
            unread_count=0,
        )
        session.add(thread)

    thread.message_count += 1
    if unread:
        thread.unread_count += 1
    # Only move the "latest" pointer forward, so a backfill of old issues does
    # not overwrite a newer subject already on the board.
    latest = _as_utc(thread.latest_received_at)
    received_at = _as_utc(received_at)
    if latest is None or received_at >= latest:
        thread.latest_subject = subject
        thread.latest_received_at = received_at
        thread.latest_gmail_thread_id = thread_id
        thread.sender_name = sender_name or thread.sender_name
        thread.dismissed = False
    return thread


async def list_newsletters(session: AsyncSession, account_id: int) -> list[NewsletterThread]:
    result = await session.execute(
        select(NewsletterThread)
        .where(
            NewsletterThread.account_id == account_id,
            NewsletterThread.dismissed.is_(False),
        )
        .order_by(NewsletterThread.latest_received_at.desc().nullslast())
    )
    return list(result.scalars().all())


# --------------------------------------------------------------------------
# action items / the board
# --------------------------------------------------------------------------


async def list_board_items(
    session: AsyncSession,
    account_id: int,
    horizon_days: int,
    today: date,
    topics: list[str] | None = None,
) -> list[ActionItem]:
    """Everything the board can show: open items plus anything already overdue.

    Snoozed items reappear once ``snoozed_until`` has passed, which is what makes
    snooze different from dismiss.
    """
    stmt = (
        select(ActionItem)
        .join(Message, ActionItem.message_id == Message.id)
        # The board links each item back to its Gmail thread, so the message
        # must be loaded up front: a lazy load during template rendering
        # raises MissingGreenlet under async SQLAlchemy.
        .options(selectinload(ActionItem.message))
        .where(
            ActionItem.account_id == account_id,
            ActionItem.is_action_item.is_(True),
            ActionItem.status.in_([ItemStatus.open, ItemStatus.snoozed]),
        )
    )
    if topics:
        stmt = stmt.join(ActionItemTopic).where(ActionItemTopic.topic_key.in_(topics))

    result = await session.execute(stmt.order_by(ActionItem.due_date.asc().nullslast()))
    items = list(result.scalars().unique().all())

    # A snoozed item is simply hidden until its date arrives.
    return [
        item
        for item in items
        if item.status is not ItemStatus.snoozed
        or (item.snoozed_until is not None and item.snoozed_until <= today)
    ]


async def set_item_status(
    session: AsyncSession, account_id: int, item_id: int, status: ItemStatus
) -> ActionItem | None:
    item = await _owned_item(session, account_id, item_id)
    if item is None:
        return None
    item.status = status
    item.completed_at = _utcnow() if status is ItemStatus.done else None
    return item


async def snooze_item(
    session: AsyncSession, account_id: int, item_id: int, until: date
) -> ActionItem | None:
    item = await _owned_item(session, account_id, item_id)
    if item is None:
        return None
    item.status = ItemStatus.snoozed
    item.snoozed_until = until
    return item


async def reschedule_item(
    session: AsyncSession, account_id: int, item_id: int, due: date | None
) -> ActionItem | None:
    item = await _owned_item(session, account_id, item_id)
    if item is None:
        return None
    item.due_date = due
    # A date the user picked is authoritative; stop marking it as a guess.
    from .models import DueConfidence

    item.due_confidence = DueConfidence.explicit if due else DueConfidence.none
    return item


async def set_item_topics(
    session: AsyncSession, account_id: int, item_id: int, topic_keys: list[str]
) -> ActionItem | None:
    item = await _owned_item(session, account_id, item_id)
    if item is None:
        return None
    item.topics.clear()
    await session.flush()
    for key in dict.fromkeys(topic_keys):
        item.topics.append(ActionItemTopic(action_item_id=item.id, topic_key=key))
    return item


async def _owned_item(session: AsyncSession, account_id: int, item_id: int) -> ActionItem | None:
    """Fetch an item only if it belongs to this account -- never by id alone."""
    result = await session.execute(
        select(ActionItem).where(
            ActionItem.id == item_id, ActionItem.account_id == account_id
        )
    )
    return result.scalar_one_or_none()


# --------------------------------------------------------------------------
# sync state
# --------------------------------------------------------------------------


async def get_sync_state(session: AsyncSession, account_id: int) -> SyncState:
    state = await session.get(SyncState, account_id)
    if state is None:
        state = SyncState(account_id=account_id)
        session.add(state)
        await session.flush()
    return state


async def accounts_needing_watch_renewal(
    session: AsyncSession, within: timedelta = timedelta(hours=24)
) -> list[Account]:
    """Watches expire after 7 days; renew well before the edge."""
    cutoff = _utcnow() + within
    result = await session.execute(
        select(Account)
        .join(SyncState, SyncState.account_id == Account.id, isouter=True)
        .where(
            Account.status == AccountStatus.active,
            Account.encrypted_refresh_token.is_not(None),
            (SyncState.watch_expiration.is_(None)) | (SyncState.watch_expiration < cutoff),
        )
    )
    return list(result.scalars().unique().all())


# --------------------------------------------------------------------------
# ingest jobs
# --------------------------------------------------------------------------


async def create_job(
    session: AsyncSession, account_id: int, query: str, max_messages: int, total: int
) -> IngestJob:
    job = IngestJob(
        account_id=account_id,
        query=query,
        max_messages=max_messages,
        total=total,
        state=JobState.running,
        started_at=_utcnow(),
    )
    session.add(job)
    await session.flush()
    return job


async def get_job(session: AsyncSession, account_id: int, job_id: int) -> IngestJob | None:
    result = await session.execute(
        select(IngestJob).where(IngestJob.id == job_id, IngestJob.account_id == account_id)
    )
    return result.scalar_one_or_none()


async def list_jobs(session: AsyncSession, account_id: int, limit: int = 10) -> list[IngestJob]:
    result = await session.execute(
        select(IngestJob)
        .where(IngestJob.account_id == account_id)
        .order_by(IngestJob.created_at.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def count_open_items(session: AsyncSession, account_id: int) -> int:
    result = await session.execute(
        select(func.count(ActionItem.id)).where(
            ActionItem.account_id == account_id,
            ActionItem.is_action_item.is_(True),
            ActionItem.status == ItemStatus.open,
        )
    )
    return int(result.scalar_one())
