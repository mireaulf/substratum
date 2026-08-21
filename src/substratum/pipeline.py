"""fetch -> dedupe -> route -> classify -> persist.

This is the one place a message becomes a board item, and both ingestion
sources feed it: live Pub/Sub notifications and on-demand backfill differ only
in where the message ids came from.  Keeping it single-path is what makes
backfill dedupe, newsletter roll-up, and classification behave identically to
live mail without a second implementation to keep in step.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from . import repositories as repo
from .classify.engine import Classifier
from .classify.newsletter import classify_bulk
from .gmail.client import GmailClient
from .gmail.parse import ParsedEmail, parse_gmail_message
from .models import ActionItem, ActionItemTopic, Message

log = structlog.get_logger(__name__)


class Outcome(StrEnum):
    classified = "classified"          # became a board item
    not_actionable = "not_actionable"  # stored, never rendered
    newsletter = "newsletter"          # rolled into its sender's thread
    duplicate = "duplicate"            # already ingested


@dataclass
class Result:
    outcome: Outcome
    message_id: str
    detail: str = ""


async def process_message(
    session: AsyncSession,
    account_id: int,
    gmail_message_id: str,
    client: GmailClient,
    classifier: Classifier,
) -> Result:
    """Ingest one Gmail message.  Safe to call twice for the same id."""
    if await repo.message_exists(session, account_id, gmail_message_id):
        return Result(Outcome.duplicate, gmail_message_id)

    raw = await client.get_message(gmail_message_id)
    parsed = parse_gmail_message(raw)
    return await ingest_parsed(session, account_id, parsed, classifier)


async def ingest_parsed(
    session: AsyncSession,
    account_id: int,
    parsed: ParsedEmail,
    classifier: Classifier,
) -> Result:
    """The half of the pipeline that needs no network, so it is directly testable."""
    gmail_message_id = parsed.gmail_message_id or ""
    verdict = classify_bulk(parsed.sender_email, parsed.subject, parsed.headers)

    message = Message(
        account_id=account_id,
        gmail_message_id=gmail_message_id,
        gmail_thread_id=parsed.gmail_thread_id or "",
        sender_email=parsed.sender_email,
        sender_name=parsed.sender_name,
        subject=parsed.subject,
        snippet=parsed.snippet,
        received_at=parsed.received_at,
        is_newsletter=verdict.is_newsletter,
        headers=parsed.headers,
    )
    session.add(message)
    await session.flush()

    # Newsletters never reach the model: they fold into their sender's row.
    if verdict.is_newsletter:
        await repo.upsert_newsletter(
            session,
            account_id=account_id,
            sender_key=verdict.sender_key,
            sender_name=parsed.sender_name,
            subject=parsed.subject,
            thread_id=parsed.gmail_thread_id,
            received_at=parsed.received_at,
            unread=parsed.is_unread,
        )
        return Result(Outcome.newsletter, gmail_message_id, verdict.sender_key)

    classification = await classifier.classify(
        sender=parsed.sender_email,
        subject=parsed.subject,
        body=parsed.body,
        received_at=parsed.received_at,
    )

    item = ActionItem(
        account_id=account_id,
        message_id=message.id,
        is_action_item=classification.is_action_item,
        title=classification.title,
        due_date=classification.due_date,
        due_confidence=classification.due_confidence,
        urgency=classification.urgency,
        reasoning=classification.reasoning,
        model=classifier.model,
    )
    session.add(item)
    await session.flush()

    for key in classification.topics:
        session.add(ActionItemTopic(action_item_id=item.id, topic_key=key))

    if not classification.is_action_item:
        # Kept, but never rendered -- so prompt changes can be audited against
        # real misses instead of guesses.
        return Result(Outcome.not_actionable, gmail_message_id, classification.reasoning[:120])

    log.info(
        "classified",
        account_id=account_id,
        title=classification.title,
        due=str(classification.due_date),
        topics=classification.topics,
    )
    return Result(Outcome.classified, gmail_message_id, classification.title)
