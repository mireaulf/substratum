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


@app.command("backfill")
def backfill_command(
    email: str = typer.Option(..., help="Which connected mailbox."),
    since: str = typer.Option("30d", help="Relative window, e.g. 7d, 30d, 6m."),
    query: str = typer.Option(None, help="Raw Gmail query; overrides --since."),
    max_messages: int = typer.Option(100, help="Hard cap. Required by design."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Count only; costs nothing."),
) -> None:
    """Pull older mail in through the same pipeline live mail uses."""
    from .auth.vault import TokenVault
    from .db import session_scope
    from .services import BackfillRefused, run_backfill

    resolved = query or f"in:inbox newer_than:{since}"

    async def go() -> None:
        async with session_scope() as session:
            account = await _require_account(session, email)
            try:
                outcome = await run_backfill(
                    session, account, TokenVault(),
                    query=resolved, max_messages=max_messages, dry_run=dry_run,
                )
            except BackfillRefused as exc:
                typer.secho(str(exc), fg="red")
                raise typer.Exit(code=1) from exc

            if outcome.dry_run:
                typer.echo(f"{outcome.matched} messages match {resolved!r}.")
            else:
                typer.echo(
                    f"job {outcome.job.id}: queued {outcome.enqueued}, "
                    f"{outcome.job.skipped_duplicate} already held."
                )

    asyncio.run(go())


@app.command("reclassify")
def reclassify(
    email: str = typer.Option(..., help="Which connected mailbox."),
    limit: int = typer.Option(200, help="Most recent N messages to re-run."),
    yes: bool = typer.Option(False, "--yes", help="Skip the confirmation."),
) -> None:
    """Re-run stored messages after editing topics.yaml.

    Uses the text already in the database, so it costs classification calls but
    no Gmail traffic. Newsletters are skipped -- they never went to the model.
    """
    from sqlalchemy import select

    from .classify.engine import Classifier
    from .db import session_scope
    from .models import ActionItem, ActionItemTopic, Message

    async def go() -> None:
        async with session_scope() as session:
            account = await _require_account(session, email)
            result = await session.execute(
                select(Message)
                .where(Message.account_id == account.id, Message.is_newsletter.is_(False))
                .order_by(Message.received_at.desc())
                .limit(limit)
            )
            messages = list(result.scalars().all())
            if not messages:
                typer.echo("Nothing to reclassify.")
                return

            if not yes:
                typer.confirm(
                    f"Reclassify {len(messages)} messages with {Classifier().model}?",
                    abort=True,
                )

            classifier = Classifier()
            changed = 0
            with typer.progressbar(messages, label="reclassifying") as progress:
                for message in progress:
                    # The stored snippet is what we have without re-fetching;
                    # good enough to re-derive topics after a vocabulary edit.
                    classification = await classifier.classify(
                        sender=message.sender_email,
                        subject=message.subject,
                        body=message.snippet or "",
                        received_at=message.received_at,
                    )
                    existing = await session.execute(
                        select(ActionItem).where(ActionItem.message_id == message.id)
                    )
                    item = existing.scalar_one_or_none()
                    if item is None:
                        continue
                    before = set(item.topic_keys)
                    item.topics.clear()
                    await session.flush()
                    for key in classification.topics:
                        item.topics.append(
                            ActionItemTopic(action_item_id=item.id, topic_key=key)
                        )
                    item.is_action_item = classification.is_action_item
                    item.reasoning = classification.reasoning
                    item.model = classifier.model
                    if before != set(classification.topics):
                        changed += 1

            typer.echo(f"Re-ran {len(messages)}; topics changed on {changed}.")

    asyncio.run(go())


async def _require_account(session, email: str):
    from . import repositories as repo

    account = await repo.get_account_by_email(session, email)
    if account is None:
        typer.secho(f"No connected mailbox for {email}.", fg="red")
        raise typer.Exit(code=1)
    return account


@app.command("doctor")
def doctor() -> None:
    """Check the configuration, and say what is wrong rather than tracebacking."""
    from .classify.schema import load_topics
    from .config import get_settings

    settings = get_settings()
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "", hint: str = "") -> None:
        # `hint` explains a failure; showing it next to a PASS reads as if it
        # were the configured value.
        checks.append((name, ok, detail or ("" if ok else hint)))

    check("database url", bool(settings.database_url), settings.database_url.split("@")[-1])
    check(
        "database driver is async",
        "+asyncpg" in settings.database_url or "sqlite" in settings.database_url,
        hint="Neon URLs need postgresql+asyncpg://, not postgresql://",
    )
    check("anthropic api key", bool(settings.anthropic_api_key))
    check("model", bool(settings.model), settings.model)

    try:
        vocab = load_topics()
        check("topics.yaml", True, f"{len(vocab.topics)} topics")
    except Exception as exc:
        check("topics.yaml", False, str(exc))

    key_ok = bool(settings.token_encryption_key)
    if key_ok:
        try:
            from .auth.vault import decrypt_token, encrypt_token

            decrypt_token(encrypt_token("probe"))
        except Exception as exc:
            key_ok, detail = False, str(exc)
        else:
            detail = "round-trips"
    else:
        detail = "unset -- refresh tokens cannot be stored"
    check("token encryption key", key_ok, detail)

    check("session secret", settings.session_secret != "dev-only-insecure-change-me",
          hint="still the insecure default")
    check("sign-in oauth client", bool(settings.signin_client_id and settings.signin_client_secret))
    check("gmail oauth client", bool(settings.gmail_client_id and settings.gmail_client_secret))
    check("pubsub topic", bool(settings.pubsub_topic), settings.pubsub_topic or "unset")
    check("cloud tasks queue", bool(settings.tasks_queue), settings.tasks_queue or "unset")
    check("worker url", bool(settings.worker_base_url), settings.worker_base_url or "unset")
    check(
        "worker oidc callers",
        bool(settings.pubsub_push_service_account and settings.tasks_service_account),
        hint="unset -- the worker cannot check WHICH service account called it",
    )
    check("allowlist", bool(settings.bootstrap_admin_list),
          ", ".join(settings.bootstrap_admin_list),
          hint="empty -- nobody can sign in")

    failures = 0
    for name, ok, detail in checks:
        mark = typer.style("PASS", fg="green") if ok else typer.style("FAIL", fg="red")
        failures += 0 if ok else 1
        typer.echo(f"{mark}  {name:<26}{detail}")

    if failures:
        typer.echo(f"\n{failures} check(s) failed.")
        raise typer.Exit(code=1)
    typer.echo("\nAll checks passed.")


def _emit(payload: dict, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    for key, value in payload.items():
        typer.echo(f"{key:>16}: {value}")


if __name__ == "__main__":
    app()
