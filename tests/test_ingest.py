"""Notification decoding, cursor handling, and backfill bounds."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from substratum import repositories as repo
from substratum.gmail.backfill import plan_backfill
from substratum.gmail.client import HistoryGoneError
from substratum.gmail.ingest import decode_notification, message_ids_since_last_sync


def _envelope(payload: dict) -> dict:
    return {"message": {"data": base64.b64encode(json.dumps(payload).encode()).decode()}}


def test_notification_is_decoded_and_normalised():
    note = decode_notification(_envelope({"emailAddress": "Me@Example.COM", "historyId": 42}))
    assert note.email_address == "me@example.com"
    assert note.history_id == "42"  # always a string; Gmail sends it as a number


@pytest.mark.parametrize("envelope", [
    {},
    {"message": {}},
    {"message": {"data": base64.b64encode(b'{"emailAddress": "a@b.com"}').decode()}},
])
def test_malformed_envelopes_are_rejected(envelope):
    with pytest.raises(ValueError):
        decode_notification(envelope)


async def test_first_sync_starts_from_now_not_the_whole_mailbox(session, account):
    """Connecting an account must not replay 1,600 existing messages."""
    client = SimpleNamespace(get_profile=AsyncMock(return_value={"historyId": "5000"}))

    ids = await message_ids_since_last_sync(session, account.id, client)

    assert ids == []
    state = await repo.get_sync_state(session, account.id)
    assert state.last_history_id == "5000"


async def test_expired_cursor_resyncs_instead_of_replaying(session, account):
    """A 404 means our cursor aged out; jumping to now beats replaying everything."""
    state = await repo.get_sync_state(session, account.id)
    state.last_history_id = "1"
    await session.flush()

    client = SimpleNamespace(
        list_history=AsyncMock(side_effect=HistoryGoneError(404, "too old")),
        get_profile=AsyncMock(return_value={"historyId": "9000"}),
    )

    ids = await message_ids_since_last_sync(session, account.id, client)

    assert ids == []
    state = await repo.get_sync_state(session, account.id)
    assert state.last_history_id == "9000"


async def test_cursor_advances_after_a_successful_sync(session, account):
    state = await repo.get_sync_state(session, account.id)
    state.last_history_id = "100"
    await session.flush()

    client = SimpleNamespace(list_history=AsyncMock(return_value={
        "history": [{"messagesAdded": [{"message": {"id": "m1", "labelIds": ["INBOX"]}}]}],
        "historyId": "200",
    }))

    ids = await message_ids_since_last_sync(session, account.id, client)

    assert ids == ["m1"]
    state = await repo.get_sync_state(session, account.id)
    assert state.last_history_id == "200"


# --------------------------------------------------------------------------
# backfill bounds
# --------------------------------------------------------------------------


def _listing_client(total: int):
    """A mailbox with `total` matching messages, paged 100 at a time."""
    async def list_messages(query, page_token=None, max_results=100):
        start = int(page_token or 0)
        page = [{"id": f"m{i}"} for i in range(start, min(start + max_results, total))]
        next_token = str(start + max_results) if start + max_results < total else None
        return {"messages": page, "nextPageToken": next_token}

    return SimpleNamespace(list_messages=list_messages)


async def test_small_result_set_is_returned_whole():
    plan = await plan_backfill(_listing_client(37), "in:inbox", max_messages=200, hard_ceiling=500)
    assert plan.matched == 37
    assert plan.truncated is False


async def test_over_cap_query_is_flagged_not_silently_truncated():
    """A mistyped query must be refusable, so the caller has to see the overflow."""
    plan = await plan_backfill(_listing_client(900), "in:inbox", max_messages=25, hard_ceiling=500)
    assert plan.truncated is True
    assert plan.matched > 25


async def test_exactly_at_the_cap_is_not_treated_as_overflow():
    plan = await plan_backfill(_listing_client(25), "in:inbox", max_messages=25, hard_ceiling=500)
    assert plan.matched == 25
    assert plan.truncated is False


async def test_hard_ceiling_overrides_a_generous_request():
    """The server-side ceiling is not something a request body can raise."""
    plan = await plan_backfill(_listing_client(900), "in:inbox", max_messages=800, hard_ceiling=50)
    assert plan.truncated is True
    assert plan.matched <= 51
