"""Deterministic bulk-mail detection.

This runs *before* the classifier and costs nothing.  Newsletters are the
majority of inbox volume, so filtering them here is both the main cost control
and the mechanism behind "keep newsletters as a single thread": every issue
from one sender folds into that sender's existing row.

The rules are RFC-based rather than heuristic guesses about subject wording.
``List-Unsubscribe`` (RFC 2369) and ``List-Id`` (RFC 2919) are set by mailing
list software and bulk senders; legitimate person-to-person mail does not carry
them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Headers whose mere presence means "this was sent to a list, not to me".
_LIST_HEADERS = ("list-unsubscribe", "list-id", "list-post", "list-help")

# `Precedence: bulk|list|junk` is the older convention for the same thing.
_BULK_PRECEDENCE = {"bulk", "list", "junk"}

# Transactional senders that set list headers but whose mail is genuinely
# per-recipient and often actionable -- a shipping exception or a failed
# payment should not disappear into a newsletter row.
_TRANSACTIONAL_HINTS = re.compile(
    r"\b(invoice|receipt|payment|overdue|past due|failed|declined|expir\w+|"
    r"renew\w*|suspend\w+|verify|confirm|appointment|reservation|booking|"
    r"facture|paiement|échu|rendez-vous|réservation)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class NewsletterVerdict:
    is_newsletter: bool
    sender_key: str
    reason: str


def _normalize_headers(headers: dict[str, str]) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items()}


def sender_key(from_email: str, headers: dict[str, str] | None = None) -> str:
    """A stable identity for grouping.

    Prefer ``List-Id``, which stays constant even when a sender rotates its
    envelope address (``news-123@mail.example.com`` → ``news-456@...``).
    Otherwise fall back to the address, with any ``+tag`` stripped.
    """
    headers = _normalize_headers(headers or {})
    list_id = headers.get("list-id", "")
    if match := re.search(r"<([^>]+)>", list_id):
        return match.group(1).strip().lower()
    if list_id.strip():
        return list_id.strip().lower()

    address = (from_email or "").strip().lower()
    if "@" in address:
        local, _, domain = address.partition("@")
        local = local.split("+", 1)[0]
        return f"{local}@{domain}"
    return address or "unknown"


def classify_bulk(
    from_email: str,
    subject: str | None,
    headers: dict[str, str],
) -> NewsletterVerdict:
    """Decide whether this message is a newsletter issue rather than an action."""
    normalized = _normalize_headers(headers)
    key = sender_key(from_email, headers)

    present = [h for h in _LIST_HEADERS if normalized.get(h)]
    precedence = normalized.get("precedence", "").strip().lower()
    bulk_precedence = precedence in _BULK_PRECEDENCE

    if not present and not bulk_precedence:
        return NewsletterVerdict(False, key, "no list or bulk headers")

    # Bulk-shaped, but the subject reads as something needing a response.
    # Let the classifier decide rather than silently filing it away.
    if subject and _TRANSACTIONAL_HINTS.search(subject):
        return NewsletterVerdict(
            False, key, "bulk headers but transactional subject; deferring to classifier"
        )

    reason = f"list headers: {', '.join(present)}" if present else f"precedence: {precedence}"
    return NewsletterVerdict(True, key, reason)
