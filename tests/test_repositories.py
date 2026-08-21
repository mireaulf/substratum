"""Behaviours the rest of the system leans on: dedupe, newsletter rollup, scoping."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from substratum import repositories as repo
from substratum.models import ActionItem, ItemStatus, Message


def _message(account_id: int, gmail_id: str, received: datetime) -> Message:
    return Message(
        account_id=account_id,
        gmail_message_id=gmail_id,
        gmail_thread_id="t-" + gmail_id,
        sender_email="a@b.com",
        subject="hi",
        received_at=received,
    )


async def test_dedupe_is_scoped_per_account(session, account, other_account, now):
    """The same Gmail id in two mailboxes is two messages, not a collision."""
    session.add(_message(account.id, "abc123", now))
    session.add(_message(other_account.id, "abc123", now))
    await session.flush()

    assert await repo.message_exists(session, account.id, "abc123") is True
    assert await repo.message_exists(session, other_account.id, "abc123") is True
    assert await repo.message_exists(session, account.id, "nope") is False


async def test_bulk_dedupe_returns_only_known_ids(session, account, now):
    session.add(_message(account.id, "one", now))
    session.add(_message(account.id, "two", now))
    await session.flush()

    found = await repo.existing_message_ids(session, account.id, ["one", "two", "three"])
    assert found == {"one", "two"}
    assert await repo.existing_message_ids(session, account.id, []) == set()


async def test_newsletter_rolls_up_to_one_row_per_sender(session, account, now):
    """Three issues from one sender stay a single thread -- the whole point."""
    for i in range(3):
        await repo.upsert_newsletter(
            session,
            account.id,
            sender_key="news@kickstarter.com",
            sender_name="Kickstarter",
            subject=f"Issue {i}",
            thread_id=f"t{i}",
            received_at=now + timedelta(days=i),
            unread=True,
        )
    await session.flush()

    threads = await repo.list_newsletters(session, account.id)
    assert len(threads) == 1
    assert threads[0].message_count == 3
    assert threads[0].unread_count == 3
    assert threads[0].latest_subject == "Issue 2"


async def test_backfilling_older_issue_does_not_rewind_latest(session, account, now):
    """A backfill of old mail must not overwrite a newer subject already shown."""
    await repo.upsert_newsletter(
        session, account.id, "news@x.com", "X", "Newest", "t2", now, unread=False
    )
    await repo.upsert_newsletter(
        session, account.id, "news@x.com", "X", "Ancient", "t1",
        now - timedelta(days=30), unread=False,
    )
    await session.flush()

    threads = await repo.list_newsletters(session, account.id)
    assert threads[0].latest_subject == "Newest"
    assert threads[0].message_count == 2


async def test_snoozed_item_hidden_until_its_date(session, account, now):
    msg = _message(account.id, "m1", now)
    session.add(msg)
    await session.flush()
    item = ActionItem(
        account_id=account.id, message_id=msg.id, title="Pay bill", due_date=date(2026, 8, 21)
    )
    session.add(item)
    await session.flush()

    await repo.snooze_item(session, account.id, item.id, until=date(2026, 8, 25))
    await session.flush()

    hidden = await repo.list_board_items(session, account.id, 7, today=date(2026, 8, 20))
    assert hidden == []

    shown = await repo.list_board_items(session, account.id, 7, today=date(2026, 8, 25))
    assert [i.id for i in shown] == [item.id]


async def test_mutations_refuse_to_touch_another_account(session, account, other_account, now):
    """Item ids are never trusted on their own."""
    msg = _message(account.id, "m1", now)
    session.add(msg)
    await session.flush()
    item = ActionItem(account_id=account.id, message_id=msg.id, title="Mine")
    session.add(item)
    await session.flush()

    assert await repo.set_item_status(session, other_account.id, item.id, ItemStatus.done) is None
    assert await repo.snooze_item(session, other_account.id, item.id, date(2026, 9, 1)) is None
    assert await repo.reschedule_item(session, other_account.id, item.id, None) is None
    assert item.status is ItemStatus.open


async def test_watch_renewal_picks_up_expiring_and_unwatched(session, account, other_account):
    account.encrypted_refresh_token = b"x"
    other_account.encrypted_refresh_token = b"x"
    state = await repo.get_sync_state(session, account.id)
    state.watch_expiration = datetime.now(UTC) + timedelta(days=6)
    await session.flush()

    due = await repo.accounts_needing_watch_renewal(session)
    # `account` is not due for 6 days; `other_account` has never been watched.
    assert [a.id for a in due] == [other_account.id]
