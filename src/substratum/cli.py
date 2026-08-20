"""Command line entry points.

``classify-file`` is the one that matters early: it exercises the whole
classification path against a real ``.eml`` with no Google Cloud, no database,
and no deployment -- so the topic list can be tuned before any of that exists.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path

import typer

app = typer.Typer(help="Substratum -- email as action items.", no_args_is_help=True)


@app.command("classify-file")
def classify_file(
    path: Path = typer.Argument(..., exists=True, readable=True, help="A .eml file."),
    today: str = typer.Option(None, help="Override today's date (YYYY-MM-DD) for testing."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON instead of a summary."),
) -> None:
    """Classify a single saved email and print the result."""
    from .classify.engine import Classifier
    from .classify.newsletter import classify_bulk
    from .gmail.parse import parse_eml

    parsed = parse_eml(path.read_bytes())
    verdict = classify_bulk(parsed.sender_email, parsed.subject, parsed.headers)

    if verdict.is_newsletter:
        payload = {
            "route": "newsletter",
            "sender_key": verdict.sender_key,
            "reason": verdict.reason,
            "subject": parsed.subject,
        }
        _emit(payload, as_json)
        return

    reference = date.fromisoformat(today) if today else None
    result = asyncio.run(
        Classifier().classify(
            sender=parsed.sender_email,
            subject=parsed.subject,
            body=parsed.body,
            received_at=parsed.received_at,
            today=reference,
        )
    )
    _emit(
        {
            "route": "classified",
            "is_action_item": result.is_action_item,
            "title": result.title,
            "due_date": result.due_date.isoformat() if result.due_date else None,
            "due_confidence": str(result.due_confidence),
            "urgency": str(result.urgency),
            "topics": result.topics,
            "reasoning": result.reasoning,
        },
        as_json,
    )


@app.command("topics")
def list_topics() -> None:
    """Show the loaded topic vocabulary."""
    from .classify.schema import get_topics

    for topic in get_topics().topics:
        typer.echo(f"{topic.key:<12} {topic.label:<22} {' '.join(topic.description.split())[:60]}")


def _emit(payload: dict, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    for key, value in payload.items():
        typer.echo(f"{key:>16}: {value}")


if __name__ == "__main__":
    app()
