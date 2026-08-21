"""Cloud Tasks fan-out.

One task per message, rather than classifying inline in the Pub/Sub handler.
That buys three things: per-message retry with backoff, a queue-level
concurrency cap that protects the Anthropic rate limit, and a fast Pub/Sub ack
so a slow classification never causes the notification to be redelivered.

Tasks carry an OIDC token so the worker -- deployed with
``--no-allow-unauthenticated`` -- will accept them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import structlog

from ..config import get_settings

log = structlog.get_logger(__name__)


@dataclass
class TaskRequest:
    account_id: int
    gmail_message_id: str
    job_id: int | None = None

    def payload(self) -> dict:
        body = {"account_id": self.account_id, "gmail_message_id": self.gmail_message_id}
        if self.job_id is not None:
            body["job_id"] = self.job_id
        return body

    @property
    def dedupe_name(self) -> str:
        """Stable per (account, message) so a retried fan-out cannot double-enqueue.

        Cloud Tasks deduplicates by name for ~1h after completion. Belt and
        braces alongside the database's unique constraint.
        """
        return f"msg-{self.account_id}-{self.gmail_message_id}"


class TaskQueue:
    """Wraps the Cloud Tasks client, or drops to inline execution locally."""

    def __init__(self, client=None) -> None:
        self._client = client
        self._settings = get_settings()

    @property
    def configured(self) -> bool:
        s = self._settings
        return bool(s.gcp_project and s.tasks_queue and s.worker_base_url)

    def _queue_path(self) -> str:
        s = self._settings
        return f"projects/{s.gcp_project}/locations/{s.gcp_location}/queues/{s.tasks_queue}"

    async def enqueue(self, request: TaskRequest) -> str | None:
        """Schedule one message for processing.  Returns the task name, if any."""
        if not self.configured:
            log.debug("cloud tasks not configured; caller must process inline")
            return None

        from google.api_core import exceptions as gcp_exceptions
        from google.cloud import tasks_v2

        client = self._client or tasks_v2.CloudTasksAsyncClient()
        s = self._settings
        task = {
            "name": f"{self._queue_path()}/tasks/{request.dedupe_name}",
            "http_request": {
                "http_method": tasks_v2.HttpMethod.POST,
                "url": f"{s.worker_base_url}/tasks/process-message",
                "headers": {"Content-Type": "application/json"},
                "body": json.dumps(request.payload()).encode(),
                "oidc_token": {
                    "service_account_email": s.tasks_service_account,
                    "audience": s.worker_base_url,
                },
            },
        }

        try:
            created = await client.create_task(parent=self._queue_path(), task=task)
            return created.name
        except gcp_exceptions.AlreadyExists:
            # A retried fan-out re-enqueuing the same message. Not an error.
            log.debug("task already queued", message_id=request.gmail_message_id)
            return None


async def enqueue_all(queue: TaskQueue, requests: list[TaskRequest]) -> int:
    enqueued = 0
    for request in requests:
        if await queue.enqueue(request) is not None:
            enqueued += 1
    return enqueued
