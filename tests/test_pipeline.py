"""The single path both ingestion sources feed."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from substratum import repositories as repo
from substratum.classify.schema import Classification, TopicVocabulary
from substratum.gmail.client import GmailClient, HistoryGoneError, collect_history_message_ids
from substratum.gmail.parse import ParsedEmail
from substratum.models import DueConfidence, Urgency
from substratum.pipeline import Outcome, ingest_parsed, process_message

VOCAB = TopicVocabulary(
    topics=[{"key": "finances", "label": "Finances", "description": "Bills."}]
)


def _classifier(**overrides):
    fields = dict(
        is_action_item=True,
        title="Pay the Hydro bill",
        due_date=None,
        due_confidence=DueConfidence.none,
        urgency=Urgency.normal,
        topics=["finances"],
        reasoning="stub",
    )
    result = Classification(**(fields | overrides))
    return SimpleNamespace(classify=AsyncMock(return_value=result), model="test-model")


def _email(**overrides) -> ParsedEmail:
    defaults = dict(
        sender_email="no-reply@hydroquebec.com",
        sender_name="Hydro-Québec",
        subject="Votre facture",
        received_at=datetime(2026, 8, 20, tzinfo=UTC),
        body="Payable au plus tard le 3 septembre.",
        headers={},
        snippet="Votre facture",
        gmail_message_id="msg-1",
        gmail_thread_id="thr-1",
        is_unread=True,
    )
    return ParsedEmail(**(defaults | overrides))


async def test_actionable_mail_becomes_a_board_item(session, account):
    result = await ingest_parsed(session, account.id, _email(), _classifier())
    await session.flush()

    assert result.outcome is Outcome.classified
    items = await repo.list_board_items(session, account.id, 7, datetime.now().date())
    assert len(items) == 1
    assert items[0].title == "Pay the Hydro bill"
    assert items[0].topic_keys == ["finances"]


async def test_non_actionable_mail_is_stored_but_never_shown(session, account):
    """Kept for auditing prompt changes; kept off the board."""
    classifier = _classifier(is_action_item=False, title="Newsletter-ish", topics=[])
    result = await ingest_parsed(session, account.id, _email(), classifier)
    await session.flush()

    assert result.outcome is Outcome.not_actionable
    assert await repo.list_board_items(session, account.id, 7, datetime.now().date()) == []


async def test_newsletter_never_reaches_the_model(session, account):
    """The cost control: bulk mail must not spend a token."""
    classifier = _classifier()
    email = _email(headers={"List-Unsubscribe": "<https://x>"}, subject="Weekly digest")

    result = await ingest_parsed(session, account.id, email, classifier)
    await session.flush()

    assert result.outcome is Outcome.newsletter
    classifier.classify.assert_not_awaited()
    threads = await repo.list_newsletters(session, account.id)
    assert len(threads) == 1 and threads[0].message_count == 1


async def test_redelivered_notification_is_a_no_op(session, account):
    """Pub/Sub delivers at least once, so the same id will arrive twice."""
    client = SimpleNamespace(get_message=AsyncMock(return_value={
        "id": "msg-1", "threadId": "thr-1", "internalDate": "1755432000000",
        "payload": {"mimeType": "text/plain",
                    "headers": [{"name": "From", "value": "a@b.com"}],
                    "body": {"data": "SGk="}},
    }))
    classifier = _classifier()

    first = await process_message(session, account.id, "msg-1", client, classifier)
    await session.flush()
    second = await process_message(session, account.id, "msg-1", client, classifier)

    assert first.outcome is Outcome.classified
    assert second.outcome is Outcome.duplicate
    # The second delivery cost neither a fetch nor a classification.
    assert client.get_message.await_count == 1
    assert classifier.classify.await_count == 1


# --------------------------------------------------------------------------
# history traversal
# --------------------------------------------------------------------------


class _FakeHistory:
    """Stands in for GmailClient.list_history across paginated responses."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = 0

    async def list_history(self, start_history_id, page_token=None):
        page = self.pages[self.calls]
        self.calls += 1
        return page


async def test_history_pages_are_walked_and_ids_deduplicated():
    """Gmail can report one message under several history records."""
    client = _FakeHistory([
        {"history": [{"messagesAdded": [
            {"message": {"id": "a", "labelIds": ["INBOX"]}},
            {"message": {"id": "b", "labelIds": ["INBOX"]}},
        ]}], "nextPageToken": "p2"},
        {"history": [{"messagesAdded": [
            {"message": {"id": "a", "labelIds": ["INBOX"]}},   # repeat
            {"message": {"id": "c", "labelIds": ["INBOX"]}},
        ]}], "historyId": "9999"},
    ])
    ids, latest = await collect_history_message_ids(client, "1000")
    assert ids == ["a", "b", "c"]
    assert latest == "9999"


async def test_mail_that_skipped_the_inbox_is_ignored():
    """Filtered or spam mail is 'added' too, but is not inbox work."""
    client = _FakeHistory([
        {"history": [{"messagesAdded": [
            {"message": {"id": "inbox", "labelIds": ["INBOX"]}},
            {"message": {"id": "spam", "labelIds": ["SPAM"]}},
            {"message": {"id": "archived", "labelIds": ["CATEGORY_PROMOTIONS"]}},
        ]}], "historyId": "5"},
    ])
    ids, _ = await collect_history_message_ids(client, "1")
    assert ids == ["inbox"]


async def test_expired_history_id_is_surfaced_distinctly():
    """A 404 here means resync, not crash -- callers must be able to tell."""
    import httpx

    transport = httpx.MockTransport(lambda request: httpx.Response(404, text="not found"))
    async with httpx.AsyncClient(transport=transport) as http:
        client = GmailClient("token", client=http)
        with pytest.raises(HistoryGoneError):
            await client.list_history("1")
