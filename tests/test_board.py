"""Board grouping: which column a thing lands in, and how topics stack."""

from __future__ import annotations

from datetime import date, timedelta

from substratum.classify.schema import TopicVocabulary
from substratum.models import ActionItem, ActionItemTopic, Urgency
from substratum.web.board import (
    LATER,
    OVERDUE,
    build_columns,
    build_matrix,
    build_unscheduled,
)

TODAY = date(2026, 8, 20)
VOCAB = TopicVocabulary(topics=[
    {"key": "finances", "label": "Finances", "description": "x", "color": "#059669"},
    {"key": "sante", "label": "Santé", "description": "x", "color": "#dc2626"},
])


def _item(title, due=None, topics=(), urgency=Urgency.normal) -> ActionItem:
    item = ActionItem(title=title, due_date=due, urgency=urgency)
    item.topics = [ActionItemTopic(topic_key=t) for t in topics]
    return item


def _column(columns, key):
    return next(c for c in columns if c.key == key)


def test_items_land_in_the_right_columns():
    items = [
        _item("late", TODAY - timedelta(days=3)),
        _item("today", TODAY),
        _item("tomorrow", TODAY + timedelta(days=1)),
        _item("far", TODAY + timedelta(days=90)),
        _item("someday", None),
    ]
    columns = build_columns(items, VOCAB, TODAY, horizon_days=7)

    assert _column(columns, OVERDUE).count == 1
    assert _column(columns, TODAY.isoformat()).count == 1
    assert _column(columns, LATER).count == 1


def test_undated_items_are_kept_off_the_timeline():
    """As the ninth column they would sit permanently off the right edge."""
    items = [_item("someday", None), _item("today", TODAY)]
    columns = build_columns(items, VOCAB, TODAY, horizon_days=7)

    assert all(c.key != "undated" for c in columns)
    assert sum(c.count for c in columns) == 1

    tray = build_unscheduled(items, VOCAB)
    assert tray.count == 1
    assert tray.groups[0].items[0].title == "someday"


def test_overdue_column_is_hidden_when_empty():
    """An always-present empty Overdue column trains you to ignore it."""
    columns = build_columns([_item("today", TODAY)], VOCAB, TODAY, horizon_days=7)
    assert all(c.key != OVERDUE for c in columns)


def test_today_and_tomorrow_are_named_not_dated():
    columns = build_columns([], VOCAB, TODAY, horizon_days=3)
    titles = [c.title for c in columns]
    assert titles[0] == "Today"
    assert titles[1] == "Tomorrow"
    assert titles[2] == "Saturday"


def test_horizon_boundary_is_inclusive():
    """A thing due exactly at the horizon belongs to its day, not to Later."""
    edge = TODAY + timedelta(days=7)
    columns = build_columns([_item("edge", edge)], VOCAB, TODAY, horizon_days=7)
    assert _column(columns, edge.isoformat()).count == 1
    assert _column(columns, LATER).count == 0


def test_day_column_lists_a_multi_topic_item_once():
    """Repeating one card inside a narrow column reads as duplicated work."""
    items = [_item("dentist bill", TODAY, topics=["finances", "sante"])]
    column = _column(build_columns(items, VOCAB, TODAY, 7), TODAY.isoformat())

    assert [g.key for g in column.groups] == ["finances"]
    assert column.count == 1


def test_column_count_does_not_double_count_multi_topic_items():
    items = [
        _item("dentist bill", TODAY, topics=["finances", "sante"]),
        _item("other", TODAY, topics=["finances"]),
    ]
    assert _column(build_columns(items, VOCAB, TODAY, 7), TODAY.isoformat()).count == 2


def test_matrix_cross_lists_a_multi_topic_item_in_every_row():
    """A matrix exists to show cross-cutting work -- here repetition is the point."""
    items = [_item("dentist bill", TODAY, topics=["finances", "sante"])]
    columns = build_columns(items, VOCAB, TODAY, 7)
    rows = build_matrix(items, columns, VOCAB, TODAY, 7)

    assert {r.key for r in rows} == {"finances", "sante"}
    assert all(r.count == 1 for r in rows)


def test_untagged_items_get_their_own_group_last():
    columns = build_columns(
        [_item("mystery", TODAY), _item("bill", TODAY, topics=["finances"])], VOCAB, TODAY, 7
    )
    groups = _column(columns, TODAY.isoformat()).groups
    assert [g.key for g in groups] == ["finances", "_untagged"]


def test_topic_order_follows_the_vocabulary_not_arrival():
    """Columns should not reshuffle as mail arrives."""
    columns = build_columns(
        [_item("a", TODAY, topics=["sante"]), _item("b", TODAY, topics=["finances"])],
        VOCAB, TODAY, 7,
    )
    assert [g.key for g in _column(columns, TODAY.isoformat()).groups] == ["finances", "sante"]


def test_urgent_items_sort_first_within_a_topic():
    columns = build_columns([
        _item("low thing", TODAY, ["finances"], Urgency.low),
        _item("urgent thing", TODAY, ["finances"], Urgency.high),
        _item("normal thing", TODAY, ["finances"], Urgency.normal),
    ], VOCAB, TODAY, 7)
    titles = [i.title for i in _column(columns, TODAY.isoformat()).groups[0].items]
    assert titles == ["urgent thing", "normal thing", "low thing"]


def test_matrix_shows_only_topics_that_have_work():
    items = [_item("bill", TODAY, ["finances"])]
    columns = build_columns(items, VOCAB, TODAY, 7)
    rows = build_matrix(items, columns, VOCAB, TODAY, 7)
    assert [r.key for r in rows] == ["finances"]
    assert all(len(r.cells) == len(columns) for r in rows)


def test_matrix_is_empty_when_the_board_is():
    assert build_matrix([], build_columns([], VOCAB, TODAY, 7), VOCAB, TODAY, 7) == []
