"""Web service: auth gating, rendering, and the backfill contract."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from substratum.auth.sessions import COOKIE_NAME, create_session
from substratum.config import get_settings
from substratum.models import (
    Account,
    ActionItem,
    ActionItemTopic,
    Base,
    Message,
    NewsletterThread,
    Urgency,
)
from substratum.web.app import app, get_session


@pytest.fixture
async def wired(monkeypatch):
    """Run the real app against a throwaway database."""
    monkeypatch.setenv("SUBSTRATUM_ENVIRONMENT", "development")
    get_settings.cache_clear()

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    shared = maker()

    async def override():
        yield shared

    app.dependency_overrides[get_session] = override
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://board") as client:
        yield client, shared
    app.dependency_overrides.clear()
    await shared.close()
    await engine.dispose()
    get_settings.cache_clear()


async def _signed_in(client, session, *, connected=True) -> Account:
    account = Account(
        email_address="mireaulf@gmail.com",
        display_name="F",
        timezone="America/Montreal",
        connected_at=datetime.now(UTC) if connected else None,
    )
    session.add(account)
    await session.flush()
    record = await create_session(session, account.id)
    await session.flush()
    client.cookies.set(COOKIE_NAME, record.id)
    return account


async def _add_item(session, account, title, due, topics=(), urgency=Urgency.normal):
    message = Message(
        account_id=account.id, gmail_message_id=f"g-{title}", gmail_thread_id="thr-1",
        sender_email="a@b.com", subject=title, received_at=datetime.now(UTC),
    )
    session.add(message)
    await session.flush()
    item = ActionItem(
        account_id=account.id, message_id=message.id, title=title,
        due_date=due, urgency=urgency,
    )
    session.add(item)
    await session.flush()
    for key in topics:
        session.add(ActionItemTopic(action_item_id=item.id, topic_key=key))
    await session.flush()
    return item


# --------------------------------------------------------------------------


async def test_signed_out_visitor_sees_the_login_page(wired):
    client, _ = wired
    response = await client.get("/")
    assert response.status_code == 200
    assert "Sign in with Google" in response.text


async def test_apis_reject_anonymous_callers(wired):
    client, _ = wired
    assert (await client.get("/board")).status_code == 401
    assert (await client.get("/api/ingest/jobs")).status_code == 401
    assert (await client.post("/items/1/done")).status_code == 401
    assert (await client.post("/api/ingest/backfill", json={})).status_code == 401


async def test_board_renders_items_grouped_by_day_and_topic(wired):
    client, session = wired
    account = await _signed_in(client, session)
    today = date.today()
    await _add_item(session, account, "Pay Hydro bill", today, ["finances"])
    await _add_item(session, account, "Book dentist", today + timedelta(days=2), ["sante"])

    response = await client.get("/")
    assert response.status_code == 200
    assert "Pay Hydro bill" in response.text
    assert "Book dentist" in response.text
    assert "Finances &amp; Impôts" in response.text or "Finances" in response.text
    assert "Today" in response.text


async def test_matrix_view_renders(wired):
    client, session = wired
    account = await _signed_in(client, session)
    await _add_item(session, account, "Pay Hydro bill", date.today(), ["finances"])

    response = await client.get("/?view=matrix")
    assert response.status_code == 200
    assert "<table" in response.text
    assert "Pay Hydro bill" in response.text


async def test_empty_board_explains_how_to_get_older_mail(wired):
    client, session = wired
    await _signed_in(client, session)
    response = await client.get("/")
    assert "Nothing scheduled" in response.text
    assert "Ingest older mail" in response.text


async def test_reconnect_banner_shows_when_access_lapsed(wired):
    client, session = wired
    from substratum.models import AccountStatus

    account = await _signed_in(client, session)
    account.status = AccountStatus.needs_reauth
    await session.flush()

    response = await client.get("/")
    assert "Reconnect Gmail" in response.text


async def test_newsletter_lane_lists_one_row_per_sender(wired):
    client, session = wired
    account = await _signed_in(client, session)
    session.add(NewsletterThread(
        account_id=account.id, sender_key="news@kickstarter.com", sender_name="Kickstarter",
        latest_subject="Projects we love", message_count=12, unread_count=3,
        latest_received_at=datetime.now(UTC),
    ))
    await session.flush()

    response = await client.get("/")
    assert "Kickstarter" in response.text
    assert "12" in response.text


async def test_inferred_due_dates_are_marked_as_guesses(wired):
    """The user must be able to tell a stated deadline from an inferred one."""
    client, session = wired
    from substratum.models import DueConfidence

    account = await _signed_in(client, session)
    item = await _add_item(session, account, "Maybe respond", date.today())
    item.due_confidence = DueConfidence.inferred
    await session.flush()

    response = await client.get("/")
    assert "inferred" in response.text


async def test_marking_done_removes_the_item(wired):
    client, session = wired
    account = await _signed_in(client, session)
    item = await _add_item(session, account, "Pay Hydro bill", date.today(), ["finances"])

    assert (await client.post(f"/items/{item.id}/done")).status_code == 200
    assert "Pay Hydro bill" not in (await client.get("/")).text


async def test_snooze_hides_until_its_date(wired):
    client, session = wired
    account = await _signed_in(client, session)
    item = await _add_item(session, account, "Later thing", date.today())

    await client.post(f"/items/{item.id}/snooze", data={"days": 7})
    assert "Later thing" not in (await client.get("/")).text


async def test_actions_on_another_accounts_item_are_404(wired):
    client, session = wired
    await _signed_in(client, session)   # signs in as the owner
    other = Account(email_address="someone@else.com")
    session.add(other)
    await session.flush()
    stranger_item = await _add_item(session, other, "Not yours", date.today())

    response = await client.post(f"/items/{stranger_item.id}/done")
    assert response.status_code == 404


async def test_backfill_requires_an_explicit_cap(wired):
    """An unbounded query could classify thousands of messages and bill for all."""
    client, session = wired
    await _signed_in(client, session)

    response = await client.post("/api/ingest/backfill", json={"query": "in:inbox"})
    assert response.status_code == 400
    assert "max_messages" in response.json()["detail"]


async def test_backfill_requires_a_query(wired):
    client, session = wired
    await _signed_in(client, session)
    response = await client.post("/api/ingest/backfill", json={"max_messages": 10})
    assert response.status_code == 400


async def test_unknown_job_is_404(wired):
    client, session = wired
    await _signed_in(client, session)
    assert (await client.get("/api/ingest/jobs/9999")).status_code == 404
