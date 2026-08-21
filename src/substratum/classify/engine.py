"""The Anthropic classification call.

Uses structured outputs (``messages.parse``) so the response is schema-validated
rather than parsed out of prose.  The ``topics`` field is constrained to a
``Literal`` built from the loaded vocabulary, so the API itself rejects an
invented topic instead of the board silently dropping it later.
"""

from __future__ import annotations

import functools
from datetime import date, datetime
from typing import Literal

import anthropic
from pydantic import BaseModel, Field, create_model

from ..config import get_settings
from ..models import DueConfidence, Urgency
from .prompt import build_system_prompt, build_user_message
from .schema import Classification, TopicVocabulary, get_topics


class _Wire(BaseModel):
    """The model's response shape.

    ``due_date`` is a plain string here rather than a ``date`` so that a
    malformed value degrades to "no date" instead of failing the whole
    classification -- one unparseable date should not lose the topics too.
    """

    is_action_item: bool = Field(description="True only if the recipient must do something.")
    title: str = Field(description="Short imperative naming the action.")
    due_date: str | None = Field(
        default=None, description="ISO date (YYYY-MM-DD), or null if there is no deadline."
    )
    due_confidence: Literal["explicit", "inferred", "none"] = "none"
    urgency: Literal["low", "normal", "high"] = "normal"
    reasoning: str = Field(description="One sentence explaining the decision.")


@functools.lru_cache
def _response_model(topic_keys: tuple[str, ...]) -> type[BaseModel]:
    """Build a response model whose `topics` enum is the live vocabulary."""
    return create_model(
        "ClassificationResponse",
        __base__=_Wire,
        topics=(
            list[Literal[topic_keys]],  # type: ignore[valid-type]
            Field(default_factory=list, description="Topic keys that apply; may be empty."),
        ),
    )


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except (ValueError, AttributeError):
        return None


class ClassifierError(RuntimeError):
    pass


class Classifier:
    """Wraps the Anthropic client.  One instance per process is enough."""

    def __init__(
        self,
        client: anthropic.AsyncAnthropic | None = None,
        vocab: TopicVocabulary | None = None,
        model: str | None = None,
        timezone: str | None = None,
    ) -> None:
        settings = get_settings()
        self.vocab = vocab or get_topics()
        self.model = model or settings.model
        self.timezone = timezone or settings.timezone
        self._client = client or anthropic.AsyncAnthropic(
            api_key=settings.anthropic_api_key,
            # The SDK already backs off on 429 and 5xx; give it more room than
            # the default 2 because a backfill can burst against the limit.
            max_retries=5,
        )

    async def classify(
        self,
        sender: str,
        subject: str | None,
        body: str,
        received_at: datetime,
        today: date | None = None,
    ) -> Classification:
        today = today or datetime.now().date()
        response_model = _response_model(tuple(self.vocab.keys))

        try:
            response = await self._client.messages.parse(
                model=self.model,
                max_tokens=2048,
                # Triage is a bounded judgement call, not deep reasoning.
                output_config={"effort": "low"},
                system=build_system_prompt(self.vocab, today, self.timezone),
                messages=[
                    {
                        "role": "user",
                        "content": build_user_message(
                            sender=sender,
                            subject=subject,
                            received_at=received_at.isoformat(),
                            body=body,
                        ),
                    }
                ],
                output_format=response_model,
            )
        except anthropic.APIError as exc:  # surfaced to the caller for retry/DLQ
            raise ClassifierError(f"classification failed: {exc}") from exc

        parsed = response.parsed_output
        if parsed is None:
            raise ClassifierError("model returned no parsable classification")

        return Classification(
            is_action_item=parsed.is_action_item,
            title=parsed.title,
            due_date=_parse_date(parsed.due_date),
            due_confidence=DueConfidence(parsed.due_confidence),
            urgency=Urgency(parsed.urgency),
            topics=list(parsed.topics),
            reasoning=parsed.reasoning,
        )
