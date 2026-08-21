"""Parsing has to survive real-world mail: encoded headers, HTML, multipart."""

from __future__ import annotations

from datetime import UTC
from pathlib import Path

from substratum.gmail.parse import parse_eml, parse_gmail_message, split_address, tidy

FIXTURES = Path(__file__).parent / "fixtures"


def test_encoded_headers_are_decoded():
    parsed = parse_eml((FIXTURES / "deadline.eml").read_bytes())
    assert parsed.sender_name == "Hydro-Québec"
    assert parsed.sender_email == "no-reply@hydroquebec.com"
    assert parsed.subject == "Votre facture est disponible"
    assert "3 septembre 2026" in parsed.body


def test_date_header_is_parsed_with_timezone():
    parsed = parse_eml((FIXTURES / "deadline.eml").read_bytes())
    assert parsed.received_at.tzinfo is not None
    assert parsed.received_at.astimezone(UTC).day == 17


def test_multipart_prefers_the_plain_text_part():
    parsed = parse_eml((FIXTURES / "newsletter.eml").read_bytes())
    assert parsed.body.strip() == "Check out these projects."
    assert "<html>" not in parsed.body


def test_gmail_payload_uses_internal_date_over_the_date_header():
    """internalDate is what Gmail sorts by; the Date header can be wrong."""
    message = {
        "id": "abc",
        "threadId": "thr",
        "labelIds": ["INBOX", "UNREAD"],
        "internalDate": "1755432000000",
        "snippet": "hello",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "Marie <marie@example.com>"},
                {"name": "Subject", "value": "Dinner"},
                {"name": "Date", "value": "Mon, 1 Jan 1990 00:00:00 +0000"},
            ],
            "body": {"data": "SGVsbG8gdGhlcmU="},  # "Hello there"
        },
    }
    parsed = parse_gmail_message(message)
    assert parsed.body == "Hello there"
    assert parsed.gmail_message_id == "abc"
    assert parsed.is_unread is True
    assert parsed.received_at.year == 2025  # from internalDate, not 1990


def test_gmail_html_only_payload_falls_back_to_stripped_html():
    import base64

    html = base64.urlsafe_b64encode(b"<p>Pay <b>now</b></p>").decode()
    message = {
        "id": "x", "threadId": "t", "internalDate": "1755432000000",
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [{"name": "From", "value": "a@b.com"}],
            "parts": [{"mimeType": "text/html", "body": {"data": html}}],
        },
    }
    assert "Pay" in parse_gmail_message(message).body


def test_quoted_reply_chain_is_trimmed():
    body = "My answer here.\n" + "padding. " * 40 + "\n-----Original Message-----\nold stuff"
    assert "old stuff" not in tidy(body)


def test_bare_address_without_display_name():
    assert split_address("plain@example.com") == ("plain@example.com", None)
