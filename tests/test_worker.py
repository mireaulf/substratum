"""Worker endpoints.

Status codes here are retry instructions to Pub/Sub and Cloud Tasks, so they
are the behaviour worth pinning down: a 5xx on a permanent failure means
infinite redelivery, and a 2xx on a transient one means silently lost mail.
"""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from substratum.config import get_settings
from substratum.worker.app import app


@pytest.fixture(autouse=True)
def local_mode(monkeypatch):
    """Development + no worker URL means no OIDC issuer to verify against."""
    monkeypatch.setenv("SUBSTRATUM_ENVIRONMENT", "development")
    monkeypatch.delenv("SUBSTRATUM_WORKER_BASE_URL", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://worker") as c:
        yield c


def _envelope(payload: dict) -> dict:
    return {"message": {"data": base64.b64encode(json.dumps(payload).encode()).decode()}}


async def test_healthz(client):
    response = await client.get("/healthz")
    assert response.status_code == 200


async def test_malformed_notification_is_acked_not_retried(client):
    """Redelivery cannot fix a payload that will never decode."""
    response = await client.post("/pubsub/gmail", json={"message": {}})
    assert response.status_code == 204


async def test_notification_for_unknown_account_is_acked(client, monkeypatch):
    """Otherwise Pub/Sub retries forever against a mailbox we don't have."""
    async def no_account(*args, **kwargs):
        return None

    import substratum.worker.app as worker

    class _Session:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    monkeypatch.setattr(worker, "session_scope", lambda: _Session())
    monkeypatch.setattr(worker.repo, "get_account_by_email", no_account)

    response = await client.post(
        "/pubsub/gmail", json=_envelope({"emailAddress": "nobody@example.com", "historyId": 1})
    )
    assert response.status_code == 204


async def test_oidc_is_enforced_once_a_worker_url_is_configured(client, monkeypatch):
    """The local relaxation must not survive into a deployed configuration."""
    monkeypatch.setenv("SUBSTRATUM_ENVIRONMENT", "production")
    monkeypatch.setenv("SUBSTRATUM_WORKER_BASE_URL", "https://worker.example.com")
    get_settings.cache_clear()

    response = await client.post("/pubsub/gmail", json=_envelope({"emailAddress": "a@b.com"}))
    assert response.status_code == 403

    response = await client.post("/tasks/process-message", json={})
    assert response.status_code == 403

    response = await client.post("/tasks/renew-watch", json={})
    assert response.status_code == 403


async def test_renew_watch_without_a_topic_asks_for_a_retry(client, monkeypatch):
    """Misconfiguration is transient from Scheduler's point of view."""
    monkeypatch.delenv("SUBSTRATUM_PUBSUB_TOPIC", raising=False)
    get_settings.cache_clear()
    response = await client.post("/tasks/renew-watch", json={})
    assert response.status_code == 503
