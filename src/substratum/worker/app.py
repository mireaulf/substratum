"""The private worker service.

Deployed with ``--no-allow-unauthenticated``, so Cloud Run IAM admits only the
Pub/Sub push and Cloud Tasks service accounts.  Every handler additionally
verifies the OIDC token, so a misconfigured binding does not become an open
ingestion endpoint.

Status codes matter here, because they are retry instructions:
  200 -- done, do not redeliver
  4xx -- permanently undeliverable, drop it (a retry would fail identically)
  5xx -- transient, please retry with backoff
"""

from __future__ import annotations

from datetime import UTC

import structlog
from fastapi import APIRouter, FastAPI, Request, Response, status

from .. import repositories as repo
from ..auth.oidc import OIDCError, verify_oidc_token
from ..auth.vault import ReauthRequired, TokenVault
from ..classify.engine import Classifier, ClassifierError
from ..config import get_settings
from ..db import session_scope
from ..gmail.ingest import decode_notification, message_ids_since_last_sync
from ..gmail.watch import register_watch
from ..models import AccountStatus, JobState
from ..pipeline import Outcome, process_message
from ..services import gmail_client_for
from ..tasks.enqueue import TaskQueue, TaskRequest, enqueue_all

log = structlog.get_logger(__name__)
router = APIRouter()

_vault = TokenVault()
_classifier: Classifier | None = None


def get_classifier() -> Classifier:
    global _classifier
    if _classifier is None:
        _classifier = Classifier()
    return _classifier


def _authorize(request: Request) -> None:
    settings = get_settings()
    # Locally there is no OIDC issuer; IAM is absent too, so this only relaxes
    # in an environment that is already not internet-reachable.
    if settings.environment == "development" and not settings.worker_base_url:
        return
    verify_oidc_token(request.headers.get("authorization"))


@router.post("/pubsub/gmail")
async def gmail_notification(request: Request) -> Response:
    """Receive a Gmail push notification and fan its messages out.

    Acknowledges as soon as the ids are queued.  Classification happens in
    Cloud Tasks, so a slow model call can never stall the subscription.
    """
    try:
        _authorize(request)
    except OIDCError as exc:
        log.warning("rejected push", error=str(exc))
        return Response(status_code=status.HTTP_403_FORBIDDEN)

    try:
        notification = decode_notification(await request.json())
    except (ValueError, TypeError) as exc:
        # Malformed forever; redelivery cannot help. Ack it away.
        log.error("undecodable notification", error=str(exc))
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    async with session_scope() as session:
        account = await repo.get_account_by_email(session, notification.email_address)
        if account is None:
            log.warning("notification for unknown account", email=notification.email_address)
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        if account.status is not AccountStatus.active:
            # Parked account: drop the notification rather than retrying against
            # a token we already know is dead.
            log.info("ignoring notification for parked account", account_id=account.id)
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        try:
            async with await gmail_client_for(session, account, _vault) as client:
                message_ids = await message_ids_since_last_sync(session, account.id, client)
        except ReauthRequired:
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        if message_ids:
            await enqueue_all(
                TaskQueue(),
                [TaskRequest(account.id, mid) for mid in message_ids],
            )
        log.info("notification handled", account_id=account.id, queued=len(message_ids))

    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/tasks/process-message")
async def process_one(request: Request) -> Response:
    """Classify a single message.  Retried by Cloud Tasks on 5xx."""
    try:
        _authorize(request)
    except OIDCError:
        return Response(status_code=status.HTTP_403_FORBIDDEN)

    body = await request.json()
    account_id = int(body["account_id"])
    gmail_message_id = str(body["gmail_message_id"])
    job_id = body.get("job_id")

    async with session_scope() as session:
        account = await repo.get_account(session, account_id)
        if account is None or account.status is not AccountStatus.active:
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        try:
            async with await gmail_client_for(session, account, _vault) as client:
                result = await process_message(
                    session, account_id, gmail_message_id, client, get_classifier()
                )
        except ReauthRequired:
            # Not retryable: the user must reconnect. Ack so Cloud Tasks stops.
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        except ClassifierError as exc:
            # Transient upstream failure -- let Cloud Tasks back off and retry.
            log.warning("classification failed; will retry", error=str(exc))
            return Response(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)

        if job_id is not None:
            await _record_job_progress(session, account_id, int(job_id), result.outcome)

    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _record_job_progress(session, account_id: int, job_id: int, outcome: Outcome) -> None:
    job = await repo.get_job(session, account_id, job_id)
    if job is None:
        return
    job.processed += 1
    if outcome is Outcome.classified:
        job.classified += 1
    elif outcome is Outcome.newsletter:
        job.newsletters += 1
    elif outcome is Outcome.duplicate:
        job.skipped_duplicate += 1
    if job.processed >= job.total and job.state is JobState.running:
        job.state = JobState.done
        from datetime import datetime

        job.finished_at = datetime.now(UTC)


@router.post("/tasks/renew-watch")
async def renew_watches(request: Request) -> Response:
    """Cloud Scheduler hourly sweep.

    Gmail expires a watch after 7 days; anything inside 24h of expiry is
    re-registered, leaving wide margin for a failed run.
    """
    try:
        _authorize(request)
    except OIDCError:
        return Response(status_code=status.HTTP_403_FORBIDDEN)

    settings = get_settings()
    if not settings.pubsub_topic:
        log.error("no pubsub topic configured; cannot renew")
        return Response(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)

    renewed = 0
    async with session_scope() as session:
        for account in await repo.accounts_needing_watch_renewal(session):
            try:
                async with await gmail_client_for(session, account, _vault) as client:
                    await register_watch(session, account.id, client, settings.pubsub_topic)
                renewed += 1
            except ReauthRequired:
                log.info("skipping parked account", account_id=account.id)
            except Exception as exc:  # one bad account must not stop the sweep
                log.error("watch renewal failed", account_id=account.id, error=str(exc))

    log.info("watch sweep complete", renewed=renewed)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


def create_app() -> FastAPI:
    app = FastAPI(title="Substratum worker", docs_url=None, redoc_url=None)
    app.include_router(router)
    return app


app = create_app()
