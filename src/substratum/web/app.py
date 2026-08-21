"""The public web service: sign-in, the board, and the item/backfill APIs."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import structlog
from fastapi import APIRouter, Depends, FastAPI, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession

from .. import repositories as repo
from ..auth import oauth
from ..auth.sessions import COOKIE_NAME, create_session, destroy_session, resolve_session
from ..auth.vault import TokenVault, encrypt_token
from ..classify.schema import get_topics
from ..config import get_settings
from ..db import session_scope
from ..gmail.watch import register_watch
from ..models import Account, ItemStatus
from ..services import BackfillRefused, gmail_client_for, run_backfill
from .board import build_columns, build_matrix, build_unscheduled

log = structlog.get_logger(__name__)

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter()
_vault = TokenVault()
# Signed-in identity is not the same as a live mailbox grant; the OAuth `state`
# is held per-flow to prevent a callback being replayed from elsewhere.
_pending_states: dict[str, str] = {}


async def get_session() -> AsyncSession:
    async with session_scope() as session:
        yield session


async def current_account(request: Request, session: AsyncSession = Depends(get_session)):
    account = await resolve_session(session, request.cookies.get(COOKIE_NAME))
    if account is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="not signed in")
    return account


def _today(account: Account) -> date:
    """Today in the account's own timezone -- 'due today' must mean their today."""
    from zoneinfo import ZoneInfo

    try:
        return datetime.now(ZoneInfo(account.timezone)).date()
    except Exception:
        return datetime.now(UTC).date()


# --------------------------------------------------------------------------
# auth
# --------------------------------------------------------------------------


@router.get("/login")
async def login() -> RedirectResponse:
    state = oauth.new_state()
    _pending_states[state] = "signin"
    return RedirectResponse(oauth.signin_url(state))


@router.get("/auth/callback")
async def auth_callback(
    request: Request, code: str = "", state: str = "",
    session: AsyncSession = Depends(get_session),
) -> Response:
    if _pending_states.pop(state, None) != "signin":
        raise HTTPException(status_code=400, detail="invalid or expired sign-in state")

    async with httpx.AsyncClient(timeout=20.0) as http:
        identity = await oauth.exchange_signin_code(code, http)

    settings = get_settings()
    await repo.ensure_allowed(session, settings.bootstrap_admin_list)
    if not await repo.is_email_allowed(session, identity.email):
        log.warning("sign-in refused", email=identity.email)
        raise HTTPException(status_code=403, detail=f"{identity.email} is not on the allowlist")

    account = await repo.upsert_account(session, identity.email, identity.name)
    web_session = await create_session(session, account.id)

    response = RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        COOKIE_NAME, web_session.id,
        httponly=True, samesite="lax",
        secure=settings.environment != "development",
        max_age=int(timedelta(days=30).total_seconds()),
    )
    return response


@router.post("/logout")
async def logout(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    await destroy_session(session, request.cookies.get(COOKIE_NAME))
    response = RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(COOKIE_NAME)
    return response


@router.get("/connect")
async def connect_gmail(account: Account = Depends(current_account)) -> RedirectResponse:
    state = oauth.new_state()
    _pending_states[state] = f"gmail:{account.id}"
    return RedirectResponse(oauth.gmail_consent_url(state))


@router.get("/auth/gmail/callback")
async def gmail_callback(
    code: str = "", state: str = "",
    account: Account = Depends(current_account),
    session: AsyncSession = Depends(get_session),
) -> Response:
    if _pending_states.pop(state, None) != f"gmail:{account.id}":
        raise HTTPException(status_code=400, detail="invalid or expired consent state")

    async with httpx.AsyncClient(timeout=20.0) as http:
        grant = await oauth.exchange_gmail_code(code, http)

    if grant.email != account.email_address:
        # The consent screen lets you pick a different account than you signed
        # in with; syncing that mailbox here would be the wrong mailbox.
        raise HTTPException(
            status_code=400,
            detail=(
                f"You granted access to {grant.email} but are signed in as "
                f"{account.email_address}. Connect the mailbox you signed in with."
            ),
        )

    account.encrypted_refresh_token = encrypt_token(grant.refresh_token)
    account.token_updated_at = datetime.now(UTC)
    account.connected_at = account.connected_at or datetime.now(UTC)
    account.status = account.status.__class__.active
    _vault.forget(account.id)

    settings = get_settings()
    if settings.pubsub_topic:
        async with await gmail_client_for(session, account, _vault) as client:
            await register_watch(session, account.id, client, settings.pubsub_topic)

    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


# --------------------------------------------------------------------------
# the board
# --------------------------------------------------------------------------


@router.get("/", response_class=HTMLResponse)
async def board(
    request: Request,
    view: str = "day",
    topics: str = "",
    session: AsyncSession = Depends(get_session),
) -> Response:
    account = await resolve_session(session, request.cookies.get(COOKIE_NAME))
    if account is None:
        return TEMPLATES.TemplateResponse(request, "login.html", {})

    return await _render_board(request, session, account, view, topics)


@router.get("/board", response_class=HTMLResponse)
async def board_fragment(
    request: Request,
    view: str = "day",
    topics: str = "",
    account: Account = Depends(current_account),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """The polled fragment, so new mail appears without a full reload."""
    return await _render_board(request, session, account, view, topics, fragment=True)


async def _render_board(
    request: Request,
    session: AsyncSession,
    account: Account,
    view: str,
    topics: str,
    fragment: bool = False,
) -> Response:
    settings = get_settings()
    vocab = get_topics()
    today = _today(account)
    selected = [t for t in topics.split(",") if t]

    items = await repo.list_board_items(
        session, account.id, settings.board_horizon_days, today, selected or None
    )
    columns = build_columns(items, vocab, today, settings.board_horizon_days)

    context = {
        "account": account,
        "columns": columns,
        "matrix": (
            build_matrix(items, columns, vocab, today, settings.board_horizon_days)
            if view == "matrix"
            else []
        ),
        "unscheduled": build_unscheduled(items, vocab),
        "newsletters": await repo.list_newsletters(session, account.id),
        "vocab": vocab,
        "selected_topics": selected,
        "view": view,
        "today": today,
        "open_count": await repo.count_open_items(session, account.id),
        "jobs": await repo.list_jobs(session, account.id, limit=3),
    }
    template = "_board.html" if fragment else "board.html"
    return TEMPLATES.TemplateResponse(request, template, context)


# --------------------------------------------------------------------------
# item actions -- local only, Gmail is never touched
# --------------------------------------------------------------------------


@router.post("/items/{item_id}/done")
async def mark_done(
    item_id: int,
    account: Account = Depends(current_account),
    session: AsyncSession = Depends(get_session),
) -> Response:
    if await repo.set_item_status(session, account.id, item_id, ItemStatus.done) is None:
        raise HTTPException(status_code=404, detail="no such item")
    return Response(status_code=200)


@router.post("/items/{item_id}/dismiss")
async def dismiss(
    item_id: int,
    account: Account = Depends(current_account),
    session: AsyncSession = Depends(get_session),
) -> Response:
    if await repo.set_item_status(session, account.id, item_id, ItemStatus.dismissed) is None:
        raise HTTPException(status_code=404, detail="no such item")
    return Response(status_code=200)


@router.post("/items/{item_id}/snooze")
async def snooze(
    item_id: int,
    days: int = Form(1),
    account: Account = Depends(current_account),
    session: AsyncSession = Depends(get_session),
) -> Response:
    until = _today(account) + timedelta(days=max(days, 1))
    if await repo.snooze_item(session, account.id, item_id, until) is None:
        raise HTTPException(status_code=404, detail="no such item")
    return Response(status_code=200)


@router.post("/items/{item_id}/due")
async def reschedule(
    item_id: int,
    due: str = Form(""),
    account: Account = Depends(current_account),
    session: AsyncSession = Depends(get_session),
) -> Response:
    parsed = date.fromisoformat(due) if due else None
    if await repo.reschedule_item(session, account.id, item_id, parsed) is None:
        raise HTTPException(status_code=404, detail="no such item")
    return Response(status_code=200)


@router.post("/items/{item_id}/topics")
async def set_topics(
    item_id: int,
    topics: str = Form(""),
    account: Account = Depends(current_account),
    session: AsyncSession = Depends(get_session),
) -> Response:
    known = set(get_topics().keys)
    keys = [t for t in topics.split(",") if t in known]
    if await repo.set_item_topics(session, account.id, item_id, keys) is None:
        raise HTTPException(status_code=404, detail="no such item")
    return Response(status_code=200)


# --------------------------------------------------------------------------
# backfill
# --------------------------------------------------------------------------


@router.post("/api/ingest/backfill")
async def backfill(
    request: Request,
    account: Account = Depends(current_account),
    session: AsyncSession = Depends(get_session),
) -> dict:
    body = await request.json()
    query = (body.get("query") or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query is required")
    if "max_messages" not in body:
        # Deliberately required: an unbounded query could classify thousands of
        # messages and bill for every one.
        raise HTTPException(status_code=400, detail="max_messages is required")

    try:
        outcome = await run_backfill(
            session, account, _vault,
            query=query,
            max_messages=int(body["max_messages"]),
            dry_run=bool(body.get("dry_run", False)),
        )
    except BackfillRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return {
        "matched": outcome.matched,
        "dry_run": outcome.dry_run,
        "job_id": outcome.job.id if outcome.job else None,
        "queued": outcome.enqueued,
        "already_held": outcome.job.skipped_duplicate if outcome.job else 0,
    }


@router.get("/api/ingest/jobs")
async def list_jobs(
    account: Account = Depends(current_account),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    return [_job_json(j) for j in await repo.list_jobs(session, account.id)]


@router.get("/api/ingest/jobs/{job_id}")
async def get_job(
    job_id: int,
    account: Account = Depends(current_account),
    session: AsyncSession = Depends(get_session),
) -> dict:
    job = await repo.get_job(session, account.id, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="no such job")
    return _job_json(job)


def _job_json(job) -> dict:
    return {
        "id": job.id,
        "query": job.query,
        "state": str(job.state),
        "total": job.total,
        "processed": job.processed,
        "classified": job.classified,
        "newsletters": job.newsletters,
        "skipped_duplicate": job.skipped_duplicate,
        "error": job.error,
    }


@router.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


def create_app() -> FastAPI:
    app = FastAPI(title="Substratum", docs_url=None, redoc_url=None)
    static = Path(__file__).parent / "static"
    static.mkdir(exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(static)), name="static")
    app.include_router(router)
    return app


app = create_app()
