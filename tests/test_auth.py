"""Vault, sessions, and OIDC guards -- the security-critical paths."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.fernet import Fernet

from substratum import repositories as repo
from substratum.auth import sessions as web_sessions
from substratum.auth.oidc import OIDCError, verify_oidc_token
from substratum.auth.vault import (
    ReauthRequired,
    TokenVault,
    VaultError,
    decrypt_token,
    encrypt_token,
)
from substratum.config import get_settings
from substratum.models import AccountStatus


@pytest.fixture(autouse=True)
def encryption_key(monkeypatch):
    monkeypatch.setenv("SUBSTRATUM_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# --------------------------------------------------------------------------
# vault
# --------------------------------------------------------------------------


def test_token_is_unreadable_at_rest():
    ciphertext = encrypt_token("1//super-secret-refresh")
    assert b"super-secret-refresh" not in ciphertext
    assert decrypt_token(ciphertext) == "1//super-secret-refresh"


def test_wrong_key_raises_rather_than_returning_garbage(monkeypatch):
    """A key rotation mistake must fail loudly, never degrade to plaintext."""
    ciphertext = encrypt_token("secret")
    monkeypatch.setenv("SUBSTRATUM_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    with pytest.raises(VaultError):
        decrypt_token(ciphertext)


def test_missing_key_refuses_to_store_plaintext(monkeypatch):
    monkeypatch.delenv("SUBSTRATUM_TOKEN_ENCRYPTION_KEY", raising=False)
    get_settings.cache_clear()
    with pytest.raises(VaultError, match="refusing to store tokens in plaintext"):
        encrypt_token("secret")


async def test_invalid_grant_parks_the_account(session, account):
    """Revocation stops ingestion cleanly and prompts a reconnect."""
    account.encrypted_refresh_token = encrypt_token("stale")
    await session.flush()

    transport = httpx.MockTransport(
        lambda request: httpx.Response(400, json={"error": "invalid_grant"})
    )
    async with httpx.AsyncClient(transport=transport) as http:
        vault = TokenVault(client=http)
        with pytest.raises(ReauthRequired):
            await vault.access_token(session, account)

    await session.flush()
    refreshed = await repo.get_account(session, account.id)
    assert refreshed.status is AccountStatus.needs_reauth
    assert refreshed.needs_reauth is True


async def test_transient_failure_leaves_the_account_active(session, account):
    """A 500 is not the user's fault; don't make them reconnect over it."""
    account.encrypted_refresh_token = encrypt_token("good")
    await session.flush()

    transport = httpx.MockTransport(lambda request: httpx.Response(503, text="unavailable"))
    async with httpx.AsyncClient(transport=transport) as http:
        vault = TokenVault(client=http)
        with pytest.raises(VaultError):
            await vault.access_token(session, account)

    assert (await repo.get_account(session, account.id)).status is AccountStatus.active


async def test_access_tokens_are_cached_not_refetched(session, account):
    account.encrypted_refresh_token = encrypt_token("good")
    await session.flush()

    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"access_token": "at-1", "expires_in": 3600})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        vault = TokenVault(client=http)
        assert await vault.access_token(session, account) == "at-1"
        assert await vault.access_token(session, account) == "at-1"

    assert len(calls) == 1


async def test_account_without_a_token_needs_reauth(session, account):
    vault = TokenVault(client=AsyncMock())
    with pytest.raises(ReauthRequired):
        await vault.access_token(session, account)


# --------------------------------------------------------------------------
# sessions
# --------------------------------------------------------------------------


async def test_session_round_trip(session, account):
    record = await web_sessions.create_session(session, account.id)
    resolved = await web_sessions.resolve_session(session, record.id)
    assert resolved is not None and resolved.id == account.id


async def test_expired_session_is_rejected_and_removed(session, account):
    record = await web_sessions.create_session(session, account.id)
    record.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await session.flush()

    assert await web_sessions.resolve_session(session, record.id) is None
    assert await web_sessions.resolve_session(session, record.id) is None


async def test_unknown_and_missing_session_ids_are_rejected(session):
    assert await web_sessions.resolve_session(session, None) is None
    assert await web_sessions.resolve_session(session, "forged-id") is None


async def test_sign_out_invalidates_immediately(session, account):
    record = await web_sessions.create_session(session, account.id)
    await web_sessions.destroy_session(session, record.id)
    await session.flush()
    assert await web_sessions.resolve_session(session, record.id) is None


# --------------------------------------------------------------------------
# oidc
# --------------------------------------------------------------------------


def test_missing_or_malformed_authorization_header_is_rejected():
    for header in [None, "", "Basic abc", "bearer-no-space"]:
        with pytest.raises(OIDCError, match="missing bearer token"):
            verify_oidc_token(header, expected_audience="https://worker")


def test_untrusted_service_account_is_rejected(monkeypatch):
    """A valid Google token proves a Google caller, not an authorised one."""
    import substratum.auth.oidc as oidc

    monkeypatch.setattr(
        oidc.id_token, "verify_oauth2_token",
        lambda *a, **k: {
            "iss": "https://accounts.google.com",
            "email": "attacker@other-project.iam.gserviceaccount.com",
            "email_verified": True,
        },
    )
    with pytest.raises(OIDCError, match="not permitted"):
        verify_oidc_token(
            "Bearer x",
            expected_audience="https://worker",
            allowed_service_accounts={"pubsub@my-project.iam.gserviceaccount.com"},
        )


def test_permitted_service_account_passes(monkeypatch):
    import substratum.auth.oidc as oidc

    monkeypatch.setattr(
        oidc.id_token, "verify_oauth2_token",
        lambda *a, **k: {
            "iss": "https://accounts.google.com",
            "email": "pubsub@my-project.iam.gserviceaccount.com",
            "email_verified": True,
        },
    )
    claims = verify_oidc_token(
        "Bearer x",
        expected_audience="https://worker",
        allowed_service_accounts={"pubsub@my-project.iam.gserviceaccount.com"},
    )
    assert claims["email"].startswith("pubsub@")


def test_unverified_service_account_email_is_rejected(monkeypatch):
    import substratum.auth.oidc as oidc

    monkeypatch.setattr(
        oidc.id_token, "verify_oauth2_token",
        lambda *a, **k: {
            "iss": "https://accounts.google.com",
            "email": "pubsub@my-project.iam.gserviceaccount.com",
            "email_verified": False,
        },
    )
    with pytest.raises(OIDCError, match="not verified"):
        verify_oidc_token(
            "Bearer x", expected_audience="https://worker",
            allowed_service_accounts={"pubsub@my-project.iam.gserviceaccount.com"},
        )
