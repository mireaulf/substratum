"""Thin async wrapper over the Gmail REST API.

Uses httpx directly rather than google-api-python-client: that library is
synchronous and builds a discovery-based client per call, which is a poor fit
for an async request handler on Cloud Run.  We need six endpoints, and they are
stable.

Every method is read-only.  The OAuth scope granted is ``gmail.readonly``, so
even a coding mistake cannot modify the mailbox.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"


class GmailError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"gmail api {status}: {message}")
        self.status = status


class HistoryGoneError(GmailError):
    """The stored historyId is older than Gmail's retention window.

    Gmail keeps roughly a week of history.  Past that it returns 404 and the
    only correct move is to resync from the profile's current historyId,
    accepting that anything in the gap is missed rather than replaying the
    entire mailbox.
    """


@dataclass
class WatchResult:
    history_id: str
    expiration_ms: int


class GmailClient:
    def __init__(self, access_token: str, client: httpx.AsyncClient | None = None) -> None:
        self._token = access_token
        self._client = client or httpx.AsyncClient(timeout=30.0)
        self._owns_client = client is None

    async def __aenter__(self) -> GmailClient:
        return self

    async def __aexit__(self, *exc_info) -> None:
        if self._owns_client:
            await self._client.aclose()

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    async def _get(self, path: str, **params: Any) -> dict:
        response = await self._client.get(
            f"{BASE}{path}", headers=self._headers, params={k: v for k, v in params.items() if v}
        )
        if response.status_code == 404 and "history" in path:
            raise HistoryGoneError(404, "historyId too old")
        if response.status_code >= 400:
            raise GmailError(response.status_code, response.text[:300])
        return response.json()

    async def get_profile(self) -> dict:
        return await self._get("/profile")

    async def get_message(self, message_id: str) -> dict:
        return await self._get(f"/messages/{message_id}", format="full")

    async def list_messages(
        self, query: str, page_token: str | None = None, max_results: int = 100
    ) -> dict:
        """Search the mailbox.  Used by backfill, never by live ingestion."""
        return await self._get(
            "/messages", q=query, pageToken=page_token, maxResults=max_results
        )

    async def list_history(
        self, start_history_id: str, page_token: str | None = None
    ) -> dict:
        """What changed since ``start_history_id``.

        Scoped to messageAdded on INBOX: we care about mail arriving, not about
        reads, stars, or label changes.
        """
        return await self._get(
            "/history",
            startHistoryId=start_history_id,
            historyTypes="messageAdded",
            labelId="INBOX",
            pageToken=page_token,
        )

    async def watch(self, topic_name: str) -> WatchResult:
        """Register push notifications to a Pub/Sub topic.

        Gmail expires this after 7 days, so it must be renewed on a schedule.
        """
        response = await self._client.post(
            f"{BASE}/watch",
            headers=self._headers,
            json={"topicName": topic_name, "labelIds": ["INBOX"], "labelFilterBehavior": "include"},
        )
        if response.status_code >= 400:
            raise GmailError(response.status_code, response.text[:300])
        data = response.json()
        return WatchResult(
            history_id=str(data["historyId"]), expiration_ms=int(data["expiration"])
        )

    async def stop_watch(self) -> None:
        await self._client.post(f"{BASE}/stop", headers=self._headers)


async def collect_history_message_ids(
    client: GmailClient, start_history_id: str
) -> tuple[list[str], str | None]:
    """Walk the history feed and return newly added message ids.

    Returns ``(message_ids, latest_history_id)``.  Ids are de-duplicated because
    Gmail can report the same message under several history records.
    """
    message_ids: list[str] = []
    seen: set[str] = set()
    latest: str | None = None
    page_token: str | None = None

    while True:
        page = await client.list_history(start_history_id, page_token)
        latest = str(page.get("historyId") or latest or start_history_id)
        for record in page.get("history", []):
            for added in record.get("messagesAdded", []):
                message = added.get("message", {})
                message_id = message.get("id")
                # Gmail reports the addition even for mail that skipped the
                # inbox (filters, spam); only take what is actually in INBOX.
                if message_id and message_id not in seen and "INBOX" in (
                    message.get("labelIds") or []
                ):
                    seen.add(message_id)
                    message_ids.append(message_id)
        page_token = page.get("nextPageToken")
        if not page_token:
            break

    return message_ids, latest
