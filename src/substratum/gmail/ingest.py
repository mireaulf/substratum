"""Turning a Pub/Sub notification into a list of message ids to process.

A notification carries only ``{emailAddress, historyId}`` -- not the mail
itself -- so the work is to diff against the cursor we stored last time.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from .. import repositories as repo
from .client import GmailClient, HistoryGoneError, collect_history_message_ids

log = structlog.get_logger(__name__)


@dataclass
class Notification:
    email_address: str
    history_id: str


def decode_notification(envelope: dict) -> Notification:
    """Unwrap a Pub/Sub push envelope.

    Shape: ``{"message": {"data": "<base64 json>", ...}, "subscription": ...}``.
    """
    raw = envelope.get("message", {}).get("data")
    if not raw:
        raise ValueError("push envelope carried no message data")
    payload = json.loads(base64.b64decode(raw).decode("utf-8"))
    if "emailAddress" not in payload or "historyId" not in payload:
        raise ValueError(f"unexpected notification payload: {sorted(payload)}")
    return Notification(
        email_address=payload["emailAddress"].lower(),
        history_id=str(payload["historyId"]),
    )


async def message_ids_since_last_sync(
    session: AsyncSession, account_id: int, client: GmailClient
) -> list[str]:
    """New inbox message ids since our stored cursor, advancing the cursor.

    Gmail keeps roughly a week of history.  If our cursor has aged out it
    returns 404, and the only sane response is to jump to the profile's current
    historyId: replaying the whole mailbox would be worse than the gap, and the
    user can pull anything missed back in through backfill.
    """
    state = await repo.get_sync_state(session, account_id)

    if state.last_history_id is None:
        profile = await client.get_profile()
        state.last_history_id = str(profile["historyId"])
        log.info("no cursor yet; starting from now", account_id=account_id)
        return []

    try:
        message_ids, latest = await collect_history_message_ids(client, state.last_history_id)
    except HistoryGoneError:
        profile = await client.get_profile()
        state.last_history_id = str(profile["historyId"])
        log.warning(
            "history expired; resynced to current",
            account_id=account_id,
            hint="use backfill to recover the gap",
        )
        return []

    if latest:
        state.last_history_id = latest
    return message_ids
