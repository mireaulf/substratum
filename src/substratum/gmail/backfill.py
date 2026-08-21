"""On-demand ingestion of older mail.

Live ingestion only ever sees what arrives after the watch is registered, so
pulling in older items needs its own entry point.  This module supplies only
the *message ids*; everything downstream -- parse, newsletter roll-up,
classification, dedupe -- is the same pipeline live mail uses.
"""

from __future__ import annotations

from dataclasses import dataclass

import structlog

from .client import GmailClient

log = structlog.get_logger(__name__)

# Gmail returns at most 500 ids per page.
_PAGE = 100


@dataclass
class BackfillPlan:
    query: str
    message_ids: list[str]
    truncated: bool

    @property
    def matched(self) -> int:
        return len(self.message_ids)


async def plan_backfill(
    client: GmailClient, query: str, max_messages: int, hard_ceiling: int
) -> BackfillPlan:
    """Resolve a Gmail search query to message ids, bounded.

    Stops one past ``max_messages`` so the caller can tell "exactly at the cap"
    from "over the cap" and refuse rather than silently truncating -- a mistyped
    query would otherwise classify thousands of messages and bill for each one.
    """
    limit = min(max_messages, hard_ceiling)
    message_ids: list[str] = []
    page_token: str | None = None

    while True:
        page = await client.list_messages(query, page_token=page_token, max_results=_PAGE)
        message_ids.extend(m["id"] for m in page.get("messages", []))
        page_token = page.get("nextPageToken")
        if not page_token or len(message_ids) > limit:
            break

    truncated = len(message_ids) > limit
    return BackfillPlan(query=query, message_ids=message_ids[: limit + 1], truncated=truncated)
