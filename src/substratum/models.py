"""Database schema.

This serves one person, but every mail-bearing table still carries
``account_id`` and all access goes through the account-scoped repository layer.
That costs nothing now and means adding a second mailbox later is additive
rather than a schema rewrite.
"""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# Postgres in production, SQLite in tests -- so the suite needs no live server.
JSONColumn = JSON().with_variant(JSONB, "postgresql")
PK = BigInteger().with_variant(Integer, "sqlite")


class Base(DeclarativeBase):
    pass


class AccountStatus(StrEnum):
    active = "active"
    needs_reauth = "needs_reauth"
    disabled = "disabled"


class ItemStatus(StrEnum):
    open = "open"
    done = "done"
    snoozed = "snoozed"
    dismissed = "dismissed"


class DueConfidence(StrEnum):
    explicit = "explicit"      # the email stated a date
    inferred = "inferred"      # the model derived one from urgency
    none = "none"


class Urgency(StrEnum):
    low = "low"
    normal = "normal"
    high = "high"


class JobState(StrEnum):
    pending = "pending"
    running = "running"
    done = "done"
    failed = "failed"
    cancelled = "cancelled"


def _ts(**kw) -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), **kw)


class Account(Base):
    """A connected Gmail mailbox.  One row per tenant."""

    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    email_address: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    display_name: Mapped[str | None] = mapped_column(String(320))
    status: Mapped[AccountStatus] = mapped_column(
        Enum(AccountStatus, name="account_status"), default=AccountStatus.active
    )

    # Refresh tokens are KMS-encrypted before they reach the database; plaintext
    # never lands here.  Access tokens are never persisted at all.
    encrypted_refresh_token: Mapped[bytes | None] = mapped_column(LargeBinary)
    kms_key_version: Mapped[str | None] = mapped_column(String(512))
    token_updated_at: Mapped[datetime | None] = _ts()

    timezone: Mapped[str] = mapped_column(String(64), default="America/Montreal")
    connected_at: Mapped[datetime | None] = _ts()
    created_at: Mapped[datetime] = _ts(server_default=func.now())

    @property
    def needs_reauth(self) -> bool:
        return self.status is AccountStatus.needs_reauth


class AllowedEmail(Base):
    """Signup allowlist.  A table, not an env var, so it is editable without a deploy."""

    __tablename__ = "allowed_emails"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    email_address: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _ts(server_default=func.now())


class Session(Base):
    """Server-side web session, so sign-out and revocation take effect at once."""

    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    expires_at: Mapped[datetime] = _ts()
    created_at: Mapped[datetime] = _ts(server_default=func.now())


class Message(Base):
    """A fetched Gmail message.  ``gmail_message_id`` is unique *per account*."""

    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("account_id", "gmail_message_id", name="uq_messages_account_gmail_id"),
        Index("ix_messages_account_received", "account_id", "received_at"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    gmail_message_id: Mapped[str] = mapped_column(String(64))
    gmail_thread_id: Mapped[str] = mapped_column(String(64), index=True)

    sender_email: Mapped[str] = mapped_column(String(320))
    sender_name: Mapped[str | None] = mapped_column(String(320))
    subject: Mapped[str | None] = mapped_column(Text)
    snippet: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = _ts()

    is_newsletter: Mapped[bool] = mapped_column(Boolean, default=False)
    headers: Mapped[dict] = mapped_column(JSONColumn, default=dict)
    created_at: Mapped[datetime] = _ts(server_default=func.now())

    action_item: Mapped[ActionItem | None] = relationship(
        back_populates="message", uselist=False, cascade="all, delete-orphan"
    )


class ActionItem(Base):
    __tablename__ = "action_items"
    __table_args__ = (
        Index("ix_action_items_board", "account_id", "status", "due_date"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    message_id: Mapped[int] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"), unique=True
    )

    # False for mail the classifier judged non-actionable.  Retained rather than
    # discarded so prompt changes can be audited against real misses.
    is_action_item: Mapped[bool] = mapped_column(Boolean, default=True)

    title: Mapped[str] = mapped_column(Text)
    due_date: Mapped[date | None] = mapped_column(Date)
    due_confidence: Mapped[DueConfidence] = mapped_column(
        Enum(DueConfidence, name="due_confidence"), default=DueConfidence.none
    )
    urgency: Mapped[Urgency] = mapped_column(Enum(Urgency, name="urgency"), default=Urgency.normal)
    status: Mapped[ItemStatus] = mapped_column(
        Enum(ItemStatus, name="item_status"), default=ItemStatus.open
    )
    snoozed_until: Mapped[date | None] = mapped_column(Date)
    completed_at: Mapped[datetime | None] = _ts()

    reasoning: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(128))
    classified_at: Mapped[datetime] = _ts(server_default=func.now())

    message: Mapped[Message] = relationship(back_populates="action_item")
    topics: Mapped[list[ActionItemTopic]] = relationship(
        back_populates="action_item",
        cascade="all, delete-orphan",
        lazy="selectin",
        # Insertion order is the classifier's own ordering, and the board treats
        # the first topic as primary -- so it must not vary between loads.
        order_by="ActionItemTopic.id",
    )

    @property
    def topic_keys(self) -> list[str]:
        return [t.topic_key for t in self.topics]


class ActionItemTopic(Base):
    """One row per (item, topic).  An item may carry several topics."""

    __tablename__ = "action_item_topics"
    __table_args__ = (
        UniqueConstraint("action_item_id", "topic_key", name="uq_item_topic"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    action_item_id: Mapped[int] = mapped_column(
        ForeignKey("action_items.id", ondelete="CASCADE"), index=True
    )
    topic_key: Mapped[str] = mapped_column(String(64), index=True)

    action_item: Mapped[ActionItem] = relationship(back_populates="topics")


class NewsletterThread(Base):
    """One persistent row per newsletter sender, however many issues arrive."""

    __tablename__ = "newsletter_threads"
    __table_args__ = (
        UniqueConstraint("account_id", "sender_key", name="uq_newsletter_account_sender"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    sender_key: Mapped[str] = mapped_column(String(320))
    sender_name: Mapped[str | None] = mapped_column(String(320))

    latest_subject: Mapped[str | None] = mapped_column(Text)
    latest_gmail_thread_id: Mapped[str | None] = mapped_column(String(64))
    latest_received_at: Mapped[datetime | None] = _ts()
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    unread_count: Mapped[int] = mapped_column(Integer, default=0)
    dismissed: Mapped[bool] = mapped_column(Boolean, default=False)


class SyncState(Base):
    """Per-account Gmail cursor and watch registration."""

    __tablename__ = "sync_state"

    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    last_history_id: Mapped[str | None] = mapped_column(String(64))
    watch_expiration: Mapped[datetime | None] = _ts()
    watch_topic: Mapped[str | None] = mapped_column(String(512))
    updated_at: Mapped[datetime] = _ts(server_default=func.now(), onupdate=func.now())


class IngestJob(Base):
    """A backfill run: bounded, resumable, and inspectable."""

    __tablename__ = "ingest_jobs"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    query: Mapped[str] = mapped_column(Text)
    state: Mapped[JobState] = mapped_column(
        Enum(JobState, name="job_state"), default=JobState.pending
    )
    max_messages: Mapped[int] = mapped_column(Integer)

    total: Mapped[int] = mapped_column(Integer, default=0)
    processed: Mapped[int] = mapped_column(Integer, default=0)
    classified: Mapped[int] = mapped_column(Integer, default=0)
    skipped_duplicate: Mapped[int] = mapped_column(Integer, default=0)
    newsletters: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)

    started_at: Mapped[datetime | None] = _ts()
    finished_at: Mapped[datetime | None] = _ts()
    created_at: Mapped[datetime] = _ts(server_default=func.now())
