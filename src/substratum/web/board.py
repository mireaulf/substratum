"""Building the board's view model.

Kept separate from rendering so the grouping rules -- which day a thing lands
in, what counts as overdue -- are testable without HTML.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from ..classify.schema import TopicVocabulary
from ..models import ActionItem, Urgency

_URGENCY_ORDER = {Urgency.high: 0, Urgency.normal: 1, Urgency.low: 2}

OVERDUE = "overdue"
LATER = "later"
UNDATED = "undated"


@dataclass
class TopicGroup:
    key: str
    label: str
    color: str
    items: list[ActionItem] = field(default_factory=list)


@dataclass
class Column:
    key: str            # "overdue" | ISO date | "later" | "undated"
    title: str
    subtitle: str = ""
    is_today: bool = False
    is_overdue: bool = False
    groups: list[TopicGroup] = field(default_factory=list)

    @property
    def count(self) -> int:
        # Distinct items: a multi-topic item may appear in several groups, and
        # counting it twice would overstate how much work the day holds.
        return len({id(item) for group in self.groups for item in group.items})


def _sort_key(item: ActionItem) -> tuple:
    return (_URGENCY_ORDER.get(item.urgency, 1), (item.title or "").lower())


def _group_by_topic(
    items: list[ActionItem], vocab: TopicVocabulary, cross_list: bool = False
) -> list[TopicGroup]:
    """Group a column's items under topic headings.

    ``cross_list`` decides what a multi-topic item does. In the matrix it is
    listed in every topic row -- that is what a matrix is for. In a day column
    it is listed once, under its first topic, with the rest shown as chips on
    the card: repeating the same card twice inside one narrow column reads as
    duplicated work rather than as a cross-reference.
    """
    groups: dict[str, TopicGroup] = {}
    for item in items:
        keys = item.topic_keys or ["_untagged"]
        if not cross_list:
            keys = keys[:1]
        for key in keys:
            group = groups.get(key)
            if group is None:
                group = TopicGroup(
                    key=key,
                    label="Untagged" if key == "_untagged" else vocab.label(key),
                    color="#94a3b8" if key == "_untagged" else vocab.color(key),
                )
                groups[key] = group
            group.items.append(item)

    for group in groups.values():
        group.items.sort(key=_sort_key)

    # Vocabulary order, with untagged last, so columns stay visually consistent
    # day to day rather than reshuffling as items come and go.
    order = {key: i for i, key in enumerate(vocab.keys)}
    return sorted(groups.values(), key=lambda g: order.get(g.key, len(order)))


def build_columns(
    items: list[ActionItem],
    vocab: TopicVocabulary,
    today: date,
    horizon_days: int,
    cross_list: bool = False,
) -> list[Column]:
    """Bucket items into Overdue / Today / next N days / Later / No date."""
    horizon_end = today + timedelta(days=horizon_days)
    buckets: dict[str, list[ActionItem]] = {OVERDUE: [], LATER: [], UNDATED: []}
    for offset in range(horizon_days + 1):
        buckets[(today + timedelta(days=offset)).isoformat()] = []

    for item in items:
        due = item.due_date
        if due is None:
            buckets[UNDATED].append(item)
        elif due < today:
            buckets[OVERDUE].append(item)
        elif due > horizon_end:
            buckets[LATER].append(item)
        else:
            buckets[due.isoformat()].append(item)

    columns: list[Column] = [
        Column(key=OVERDUE, title="Overdue", subtitle="past due", is_overdue=True)
    ]
    for offset in range(horizon_days + 1):
        day = today + timedelta(days=offset)
        columns.append(
            Column(
                key=day.isoformat(),
                title=_day_title(day, offset),
                subtitle=day.strftime("%a %d %b"),
                is_today=offset == 0,
            )
        )
    columns.append(Column(key=LATER, title="Later", subtitle=f"after {horizon_end:%d %b}"))

    for column in columns:
        column.groups = _group_by_topic(buckets[column.key], vocab, cross_list)

    # Overdue is only worth a column when something is actually in it.
    return [c for c in columns if c.key != OVERDUE or c.count]


def build_unscheduled(items: list[ActionItem], vocab: TopicVocabulary) -> Column:
    """Items with no due date.

    Deliberately not a column on the day board: they are not points on a
    timeline, and as the last of nine columns they would sit permanently off
    the right edge -- which is exactly where undated work goes to be forgotten.
    """
    column = Column(key=UNDATED, title="No date", subtitle="unscheduled")
    column.groups = _group_by_topic([i for i in items if i.due_date is None], vocab)
    return column


def _day_title(day: date, offset: int) -> str:
    if offset == 0:
        return "Today"
    if offset == 1:
        return "Tomorrow"
    return day.strftime("%A")


@dataclass
class MatrixCell:
    column_key: str
    items: list[ActionItem] = field(default_factory=list)


@dataclass
class MatrixRow:
    key: str
    label: str
    color: str
    cells: list[MatrixCell]

    @property
    def count(self) -> int:
        return sum(len(c.items) for c in self.cells)


def build_matrix(
    items: list[ActionItem],
    columns: list[Column],
    vocab: TopicVocabulary,
    today: date,
    horizon_days: int,
) -> list[MatrixRow]:
    """Pivot the columns into topic rows x day columns.

    Only topics that actually have work are shown; a grid of empty rows is
    noise, not information.
    """
    # Rebuild the columns with cross-listing on: in the matrix an item genuinely
    # belongs in every one of its topic rows.
    cross = build_columns(items, vocab, today, horizon_days, cross_list=True)
    by_key = {column.key: column for column in cross}

    rows: list[MatrixRow] = []
    for topic in vocab.topics:
        cells = [
            MatrixCell(
                column_key=column.key,
                items=next(
                    (g.items for g in by_key[column.key].groups if g.key == topic.key), []
                ),
            )
            for column in columns
        ]
        row = MatrixRow(key=topic.key, label=topic.label, color=topic.color, cells=cells)
        if row.count:
            rows.append(row)

    untagged = [
        MatrixCell(
            column_key=column.key,
            items=next(
                (g.items for g in by_key[column.key].groups if g.key == "_untagged"), []
            ),
        )
        for column in columns
    ]
    row = MatrixRow(key="_untagged", label="Untagged", color="#94a3b8", cells=untagged)
    if row.count:
        rows.append(row)
    return rows
