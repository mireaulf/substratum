"""Classifier behaviour, with the Anthropic call mocked.

These assert the parts we own -- schema constraint, date resolution, coherence
of due_date vs due_confidence -- not the model's judgement.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from substratum.classify.engine import Classifier, ClassifierError, _response_model
from substratum.classify.prompt import build_system_prompt, build_user_message
from substratum.classify.schema import Classification, TopicVocabulary, load_topics
from substratum.models import DueConfidence

VOCAB = TopicVocabulary(
    topics=[
        {"key": "finances", "label": "Finances", "description": "Bills and taxes."},
        {"key": "sante", "label": "Santé", "description": "Medical."},
    ]
)


def _client_returning(**fields):
    """A stub Anthropic client whose parse() returns one canned classification."""
    model = _response_model(("finances", "sante"))
    payload = {
        "is_action_item": True,
        "title": "Pay the invoice",
        "due_date": None,
        "due_confidence": "none",
        "urgency": "normal",
        "topics": [],
        "reasoning": "stub",
    } | fields
    client = SimpleNamespace(messages=SimpleNamespace(parse=AsyncMock(
        return_value=SimpleNamespace(parsed_output=model(**payload))
    )))
    return client


async def _classify(**fields) -> Classification:
    classifier = Classifier(client=_client_returning(**fields), vocab=VOCAB, model="test")
    return await classifier.classify(
        sender="a@b.com",
        subject="Invoice",
        body="Please pay.",
        received_at=datetime(2026, 8, 20, tzinfo=UTC),
        today=date(2026, 8, 20),
    )


async def test_iso_due_date_is_parsed():
    result = await _classify(due_date="2026-09-03", due_confidence="explicit")
    assert result.due_date == date(2026, 9, 3)
    assert result.due_confidence is DueConfidence.explicit


async def test_unparseable_date_degrades_without_losing_the_rest():
    """One bad date should not cost us the topics and title too."""
    result = await _classify(due_date="next Friday sometime", topics=["finances"])
    assert result.due_date is None
    assert result.due_confidence is DueConfidence.none
    assert result.topics == ["finances"]
    assert result.title == "Pay the invoice"


async def test_date_without_confidence_is_marked_inferred():
    """A rendered date always carries an honest confidence marker."""
    result = await _classify(due_date="2026-09-03", due_confidence="none")
    assert result.due_confidence is DueConfidence.inferred


async def test_confidence_without_date_is_reset():
    result = await _classify(due_date=None, due_confidence="explicit")
    assert result.due_confidence is DueConfidence.none


async def test_topics_are_deduplicated():
    result = await _classify(topics=["finances", "finances", "sante"])
    assert result.topics == ["finances", "sante"]


async def test_schema_forbids_topics_outside_the_vocabulary():
    """The API rejects an invented topic; it never reaches the board."""
    model = _response_model(("finances", "sante"))
    with pytest.raises(ValidationError):
        model(
            is_action_item=True, title="x", reasoning="x",
            topics=["not_a_real_topic"],
        )


async def test_api_failure_raises_rather_than_returning_junk():
    import anthropic

    client = SimpleNamespace(messages=SimpleNamespace(
        parse=AsyncMock(side_effect=anthropic.APIError("boom", request=None, body=None))
    ))
    classifier = Classifier(client=client, vocab=VOCAB, model="test")
    with pytest.raises(ClassifierError):
        await classifier.classify(
            sender="a@b.com", subject="x", body="y",
            received_at=datetime(2026, 8, 20, tzinfo=UTC),
        )


def test_prompt_carries_today_and_the_topic_rubric():
    prompt = build_system_prompt(VOCAB, date(2026, 8, 20), "America/Montreal")
    assert "2026-08-20" in prompt
    assert "Thursday" in prompt          # so "by Friday" resolves correctly
    assert "America/Montreal" in prompt
    assert "finances (Finances): Bills and taxes." in prompt


def test_long_bodies_are_truncated():
    rendered = build_user_message("a@b.com", "s", "2026-08-20", "x" * 10_000)
    assert "truncated" in rendered
    assert len(rendered) < 7000


def test_shipped_topics_file_is_valid():
    """The starter vocabulary must actually load -- it gates every request."""
    vocab = load_topics()
    assert len(vocab.topics) >= 5
    assert len(set(vocab.keys)) == len(vocab.keys)
    assert all(t.description.strip() for t in vocab.topics)


def test_topics_path_falls_back_to_the_packaged_copy(tmp_path, monkeypatch):
    """In a container the source tree is gone, so a repo-relative path resolves
    to nothing and the first classification would crash."""
    from substratum.config import PACKAGE_ROOT, default_topics_path

    monkeypatch.chdir(tmp_path)          # no ./config here
    monkeypatch.setattr("substratum.config.REPO_ROOT", tmp_path / "nonexistent")

    resolved = default_topics_path()
    assert resolved == PACKAGE_ROOT / "default_topics.yaml"


def test_cwd_config_wins_over_the_packaged_default(tmp_path, monkeypatch):
    """An operator's edited topics.yaml must beat the shipped copy."""
    from substratum.config import default_topics_path

    (tmp_path / "config").mkdir()
    local = tmp_path / "config" / "topics.yaml"
    local.write_text("topics: []")
    monkeypatch.chdir(tmp_path)

    assert default_topics_path() == local
