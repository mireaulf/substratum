"""Gmail watch registration and renewal.

Gmail expires a watch after 7 days, so this is not optional plumbing: without
renewal, live ingestion silently stops.  Cloud Scheduler calls the renewal
endpoint hourly and anything expiring inside 24h is re-registered, which leaves
a wide margin for a failed run.
"""

from __future__ import annotations

from datetime import UTC, datetime

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from .. import repositories as repo
from .client import GmailClient

log = structlog.get_logger(__name__)


async def register_watch(
    session: AsyncSession, account_id: int, client: GmailClient, topic_name: str
) -> datetime:
    """(Re-)register push notifications and record the new expiry.

    On a first registration the profile's current historyId becomes the
    starting cursor, so we never try to replay mail from before the account was
    connected.
    """
    result = await client.watch(topic_name)
    state = await repo.get_sync_state(session, account_id)

    expiration = datetime.fromtimestamp(result.expiration_ms / 1000, tz=UTC)
    state.watch_expiration = expiration
    state.watch_topic = topic_name
    if state.last_history_id is None:
        state.last_history_id = result.history_id

    log.info("watch registered", account_id=account_id, expires=expiration.isoformat())
    return expiration
