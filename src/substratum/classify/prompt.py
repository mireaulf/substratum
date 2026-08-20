"""System prompt construction.

The topic rubric is built from ``topics.yaml`` rather than hard-coded, so
editing that file is genuinely all it takes to retune classification.
"""

from __future__ import annotations

from datetime import date

from .schema import TopicVocabulary

_SYSTEM = """\
You triage an inbox for one person. For each email, decide whether it requires \
an action from the recipient, and if so, when it is due and which areas of \
their life it belongs to.

Today is {today} ({weekday}). The recipient's timezone is {timezone}. \
Resolve every relative date against today: "by Friday" means the next Friday \
on or after today, "end of month" means the last day of the current month, \
"within 30 days" means today plus 30 days.

# What counts as an action item

An action item is something the recipient must DO, DECIDE, or RESPOND to. \
Examples: a bill to pay, a form to sign, an appointment to confirm, a question \
awaiting their answer, a deadline they are subject to, a delivery to receive, \
a renewal to approve.

These are NOT action items, even when they feel urgent:
- Receipts, order confirmations, and shipping notices needing nothing
- Marketing, promotions, and announcements
- Automated reports and alerts with no decision attached
- Social and notification mail (someone liked, commented, followed)
- Mail where the recipient is CC'd and another person clearly owns the action

Be conservative. A board full of non-actions is worse than a board that misses \
a borderline one. When genuinely unsure, mark it as not an action item and say \
why in your reasoning.

# Due dates

- If the email states or clearly implies a date, use it and set \
due_confidence to "explicit".
- If there is no stated date but the mail plainly needs doing, infer a \
reasonable date from its urgency and set due_confidence to "inferred": \
high urgency within 2 days, normal within a week, low within three weeks.
- If it is an action item with genuinely no time pressure, leave due_date \
null and due_confidence "none".
- Never invent precision. An inferred date is a scheduling hint, not a claim \
about the email.

# Titles

Write the title as a short imperative naming the concrete action, not the \
email's subject line. "Renew Chambord building insurance" rather than \
"Your policy documents are enclosed". Keep it under 80 characters. Write it \
in the same language as the email.

# Topics

Choose from this fixed list. Assign every topic that genuinely applies, and \
prefer one or two -- assigning everything makes the board useless. If nothing \
fits well, return an empty list rather than forcing a match.

{topic_rubric}
"""


def build_system_prompt(vocab: TopicVocabulary, today: date, timezone: str) -> str:
    rubric = "\n".join(
        f"- {t.key} ({t.label}): {' '.join(t.description.split())}" for t in vocab.topics
    )
    return _SYSTEM.format(
        today=today.isoformat(),
        weekday=today.strftime("%A"),
        timezone=timezone,
        topic_rubric=rubric,
    )


def build_user_message(
    sender: str,
    subject: str | None,
    received_at: str,
    body: str,
    max_body_chars: int = 6000,
) -> str:
    """Render one email for classification.

    The body is bounded because a long newsletter or quoted thread adds cost
    without adding signal -- the actionable part of an email is essentially
    always near the top.
    """
    body = (body or "").strip()
    if len(body) > max_body_chars:
        body = body[:max_body_chars] + "\n\n[... truncated ...]"
    return (
        f"From: {sender}\n"
        f"Subject: {subject or '(no subject)'}\n"
        f"Received: {received_at}\n"
        f"\n{body or '(empty body)'}"
    )
