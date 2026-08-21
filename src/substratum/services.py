"""Operations the web and worker services share.

Both entry points need the same things -- an authenticated Gmail client for an
account, a backfill that behaves identically from the API or the CLI -- so they
live here rather than being duplicated per surface.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from . import repositories as repo
from .auth.vault import TokenVault
from .config import get_settings
from .gmail.backfill import plan_backfill
from .gmail.client import GmailClient
from .models import Account, IngestJob, JobState
from .tasks.enqueue import TaskQueue, TaskRequest, enqueue_all

log = structlog.get_logger(__name__)


class BackfillRefused(ValueError):
    """The requested query would exceed the cap the caller declared."""


@dataclass
class BackfillOutcome:
    matched: int
    job: IngestJob | None
    dry_run: bool
    enqueued: int = 0


async def gmail_client_for(
    session: AsyncSession, account: Account, vault: TokenVault
) -> GmailClient:
    token = await vault.access_token(session, account)
    return GmailClient(token)


async def run_backfill(
    session: AsyncSession,
    account: Account,
    vault: TokenVault,
    query: str,
    max_messages: int,
    dry_run: bool,
    queue: TaskQueue | None = None,
) -> BackfillOutcome:
    """Resolve a query to messages and fan them out for classification.

    ``dry_run`` returns the match count without fetching a single body or
    spending a token, so the cost is visible before it is incurred.
    """
    settings = get_settings()

    async with await gmail_client_for(session, account, vault) as client:
        plan = await plan_backfill(
            client, query, max_messages, hard_ceiling=settings.backfill_max_messages
        )

        if plan.truncated:
            raise BackfillRefused(
                f"query matches more than {max_messages} messages. Narrow it, or raise "
                f"max_messages (ceiling {settings.backfill_max_messages})."
            )

        if dry_run:
            return BackfillOutcome(matched=plan.matched, job=None, dry_run=True)

        # Skip what we already hold before creating work.  Re-running a wider
        # window should be cheap, not a re-classification of everything.
        already = await repo.existing_message_ids(session, account.id, plan.message_ids)
        pending = [m for m in plan.message_ids if m not in already]

        job = await repo.create_job(
            session,
            account_id=account.id,
            query=query,
            max_messages=max_messages,
            total=len(pending),
        )
        job.skipped_duplicate = len(already)

        if not pending:
            job.state = JobState.done
            job.finished_at = datetime.now(UTC)
            return BackfillOutcome(matched=plan.matched, job=job, dry_run=False)

        queue = queue or TaskQueue()
        enqueued = await enqueue_all(
            queue,
            [
                TaskRequest(account_id=account.id, gmail_message_id=mid, job_id=job.id)
                for mid in pending
            ],
        )

        log.info(
            "backfill queued",
            account_id=account.id,
            query=query,
            matched=plan.matched,
            pending=len(pending),
            already_held=len(already),
        )
        return BackfillOutcome(
            matched=plan.matched, job=job, dry_run=False, enqueued=enqueued
        )
