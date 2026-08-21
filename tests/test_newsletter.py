"""The free, deterministic filter that keeps bulk mail off the board."""

from __future__ import annotations

from substratum.classify.newsletter import classify_bulk, sender_key

# Shapes taken from real mail: a marketing send, a mailing list, a person.
NEWSLETTER = {
    "From": "Kickstarter <news@e.kickstarter.com>",
    "List-Unsubscribe": "<https://e.kickstarter.com/u/abc>, <mailto:u@e.kickstarter.com>",
    "Precedence": "bulk",
}
MAILING_LIST = {
    "From": "python-dev@python.org",
    "List-Id": "Python core developers <python-dev.python.org>",
    "List-Post": "<mailto:python-dev@python.org>",
}
PERSONAL = {"From": "Marie <marie@example.com>"}
# Bulk-shaped but genuinely actionable -- the case that must not be swallowed.
TRANSACTIONAL = {
    "From": "Hydro-Québec <no-reply@hydroquebec.com>",
    "List-Unsubscribe": "<https://hydroquebec.com/u>",
}


def test_marketing_send_is_a_newsletter():
    verdict = classify_bulk("news@e.kickstarter.com", "Projects we love", NEWSLETTER)
    assert verdict.is_newsletter is True


def test_mailing_list_is_a_newsletter():
    verdict = classify_bulk("python-dev@python.org", "PEP 999 discussion", MAILING_LIST)
    assert verdict.is_newsletter is True


def test_personal_mail_is_never_a_newsletter():
    verdict = classify_bulk("marie@example.com", "Dinner Friday?", PERSONAL)
    assert verdict.is_newsletter is False
    assert "no list" in verdict.reason


def test_actionable_mail_escapes_the_newsletter_lane():
    """An overdue bill sent with bulk headers must still reach the classifier."""
    for subject in [
        "Votre facture est échue",
        "Payment failed for your subscription",
        "Action required: verify your account",
        "Your appointment is tomorrow",
        "Your domain will expire in 7 days",
    ]:
        verdict = classify_bulk("no-reply@hydroquebec.com", subject, TRANSACTIONAL)
        assert verdict.is_newsletter is False, subject


def test_ordinary_bulk_subject_stays_filtered():
    verdict = classify_bulk("no-reply@hydroquebec.com", "Nos conseils du mois", TRANSACTIONAL)
    assert verdict.is_newsletter is True


def test_header_lookup_is_case_insensitive():
    """Gmail and IMAP disagree on header casing; both must work."""
    lower = classify_bulk("a@b.com", "News", {"list-unsubscribe": "<https://x>"})
    upper = classify_bulk("a@b.com", "News", {"List-Unsubscribe": "<https://x>"})
    assert lower.is_newsletter is upper.is_newsletter is True


def test_sender_key_prefers_list_id_over_rotating_address():
    """Bulk senders rotate envelope addresses; List-Id is the stable identity."""
    first = sender_key("news-1001@mail.substack.com", MAILING_LIST | {})
    second = sender_key("news-2002@mail.substack.com", MAILING_LIST | {})
    assert first == second == "python-dev.python.org"


def test_sender_key_strips_plus_tags_and_case():
    assert sender_key("News+weekly@Example.COM") == "news@example.com"
    assert sender_key("news@example.com") == sender_key("news+deals@example.com")
