"""The classification contract, and the topic vocabulary it is built from."""

from __future__ import annotations

import functools
from datetime import date
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, field_validator

from ..config import get_settings
from ..models import DueConfidence, Urgency


class Topic(BaseModel):
    key: str
    label: str
    description: str
    color: str = "#64748b"


class TopicVocabulary(BaseModel):
    """The closed set of topics the classifier may choose from."""

    topics: list[Topic]

    @property
    def keys(self) -> list[str]:
        return [t.key for t in self.topics]

    def get(self, key: str) -> Topic | None:
        return next((t for t in self.topics if t.key == key), None)

    def label(self, key: str) -> str:
        topic = self.get(key)
        return topic.label if topic else key

    def color(self, key: str) -> str:
        topic = self.get(key)
        return topic.color if topic else "#64748b"


def load_topics(path: Path | None = None) -> TopicVocabulary:
    path = path or get_settings().topics_path
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    vocab = TopicVocabulary.model_validate(data)
    if not vocab.topics:
        raise ValueError(f"{path} defines no topics")
    duplicates = {k for k in vocab.keys if vocab.keys.count(k) > 1}
    if duplicates:
        raise ValueError(f"{path} has duplicate topic keys: {sorted(duplicates)}")
    return vocab


@functools.lru_cache
def get_topics() -> TopicVocabulary:
    return load_topics()


class Classification(BaseModel):
    """What the model returns for one email.

    ``topics`` is constrained to the vocabulary by the tool schema, but it is
    re-validated here: a model can still emit something unexpected, and an
    invented topic would silently vanish from every board filter.
    """

    is_action_item: bool
    title: str
    due_date: date | None = None
    due_confidence: DueConfidence = DueConfidence.none
    urgency: Urgency = Urgency.normal
    topics: list[str] = Field(default_factory=list)
    reasoning: str = ""

    @field_validator("topics")
    @classmethod
    def _known_topics_only(cls, value: list[str]) -> list[str]:
        known = set(get_topics().keys)
        return list(dict.fromkeys(t for t in value if t in known))

    @field_validator("title")
    @classmethod
    def _trim_title(cls, value: str) -> str:
        value = " ".join(value.split())
        return value[:200] if value else "(untitled)"

    def model_post_init(self, _context) -> None:
        # A date with no confidence, or confidence with no date, is incoherent;
        # normalise rather than letting the board render a contradiction.
        if self.due_date is None and self.due_confidence is not DueConfidence.none:
            object.__setattr__(self, "due_confidence", DueConfidence.none)
        elif self.due_date is not None and self.due_confidence is DueConfidence.none:
            object.__setattr__(self, "due_confidence", DueConfidence.inferred)
