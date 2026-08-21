"""Turning raw mail into the handful of fields classification needs.

Handles both ``.eml`` bytes (for offline dry runs) and the Gmail API's nested
payload structure, so the classifier sees one shape either way.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email import message_from_bytes, policy
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime

_WS = re.compile(r"[ \t]+")
_BLANK_LINES = re.compile(r"\n{3,}")
_TAG = re.compile(r"<[^>]+>")
_STYLE_SCRIPT = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
# Quoted replies and signatures add tokens without adding signal.
_QUOTE_MARKERS = (
    "\n-----Original Message-----",
    "\n________________________________",
)


@dataclass
class ParsedEmail:
    sender_email: str
    sender_name: str | None
    subject: str | None
    received_at: datetime
    body: str
    headers: dict[str, str] = field(default_factory=dict)
    snippet: str = ""
    gmail_message_id: str | None = None
    gmail_thread_id: str | None = None
    is_unread: bool = False


def _decode(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def split_address(raw: str) -> tuple[str, str | None]:
    """Split ``Name <addr@host>`` into (address, name)."""
    raw = _decode(raw).strip()
    if match := re.match(r"^(.*?)\s*<([^>]+)>\s*$", raw):
        name = match.group(1).strip().strip('"') or None
        return match.group(2).strip().lower(), name
    return raw.lower(), None


def html_to_text(html: str) -> str:
    text = _STYLE_SCRIPT.sub(" ", html)
    text = re.sub(r"<br\s*/?>|</p>|</div>|</tr>", "\n", text, flags=re.IGNORECASE)
    text = _TAG.sub(" ", text)
    for entity, char in (
        ("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"),
        ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'"),
    ):
        text = text.replace(entity, char)
    return text


def tidy(text: str) -> str:
    """Collapse the whitespace that HTML-to-text conversion leaves behind."""
    for marker in _QUOTE_MARKERS:
        index = text.find(marker)
        if index > 200:  # keep short replies whose content is above the quote
            text = text[:index]
    lines = [_WS.sub(" ", line).strip() for line in text.splitlines()]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()


def parse_eml(raw: bytes) -> ParsedEmail:
    """Parse a raw RFC 822 message.  Used by ``substratum classify-file``."""
    message = message_from_bytes(raw, policy=policy.default)
    headers = {k: _decode(v) for k, v in message.items()}

    body = ""
    if message.is_multipart():
        # Prefer text/plain; fall back to the HTML part stripped to text.
        for part in message.walk():
            if part.get_content_type() == "text/plain" and not part.get_filename():
                body = part.get_content()
                break
        else:
            for part in message.walk():
                if part.get_content_type() == "text/html" and not part.get_filename():
                    body = html_to_text(part.get_content())
                    break
    else:
        content = message.get_content()
        body = html_to_text(content) if message.get_content_type() == "text/html" else content

    sender_email, sender_name = split_address(message.get("From", ""))
    body = tidy(body)
    return ParsedEmail(
        sender_email=sender_email,
        sender_name=sender_name,
        subject=_decode(message.get("Subject")) or None,
        received_at=_parse_date(message.get("Date")),
        body=body,
        headers=headers,
        snippet=body[:200],
    )


def _parse_date(raw: str | None) -> datetime:
    if raw:
        try:
            parsed = parsedate_to_datetime(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed
        except (TypeError, ValueError):
            pass
    return datetime.now(UTC)


# --------------------------------------------------------------------------
# Gmail API payloads
# --------------------------------------------------------------------------


def _b64(data: str | None) -> str:
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    try:
        return base64.urlsafe_b64decode(padded).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _walk_parts(payload: dict, mime: str) -> str:
    """Depth-first search for the first body of the given MIME type."""
    if payload.get("mimeType") == mime and not payload.get("filename"):
        return _b64(payload.get("body", {}).get("data"))
    for part in payload.get("parts") or []:
        if found := _walk_parts(part, mime):
            return found
    return ""


def parse_gmail_message(message: dict) -> ParsedEmail:
    """Parse a Gmail ``users.messages.get`` response (format=full)."""
    payload = message.get("payload", {})
    headers = {h["name"]: _decode(h.get("value", "")) for h in payload.get("headers", [])}
    lookup = {k.lower(): v for k, v in headers.items()}

    body = _walk_parts(payload, "text/plain")
    if not body:
        body = html_to_text(_walk_parts(payload, "text/html"))

    sender_email, sender_name = split_address(lookup.get("from", ""))

    # internalDate is epoch milliseconds and is what Gmail sorts by; the Date
    # header is sender-supplied and can be wrong or missing.
    if raw_ts := message.get("internalDate"):
        received_at = datetime.fromtimestamp(int(raw_ts) / 1000, tz=UTC)
    else:
        received_at = _parse_date(lookup.get("date"))

    body = tidy(body)
    return ParsedEmail(
        sender_email=sender_email,
        sender_name=sender_name,
        subject=lookup.get("subject") or None,
        received_at=received_at,
        body=body,
        headers=headers,
        snippet=message.get("snippet") or body[:200],
        gmail_message_id=message.get("id"),
        gmail_thread_id=message.get("threadId"),
        is_unread="UNREAD" in (message.get("labelIds") or []),
    )
