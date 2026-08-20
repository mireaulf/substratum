"""Refresh-token storage and access-token minting.

A Gmail refresh token is standing read access to an entire mailbox, so it is
encrypted before it reaches the database: a database compromise on its own
yields ciphertext.  Access tokens are never persisted -- they are minted per
use and held in memory.

Fernet with a key from Secret Manager is the proportionate choice for a
single-user deployment.  Cloud KMS would be the answer for many tenants; the
interface here is narrow enough that swapping it is contained.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import httpx
import structlog
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.ext.asyncio import AsyncSession

from .. import repositories as repo
from ..config import get_settings
from ..models import Account

log = structlog.get_logger(__name__)

TOKEN_URL = "https://oauth2.googleapis.com/token"
# Refresh a little early rather than racing the expiry mid-request.
_EXPIRY_SKEW_SECONDS = 120


class ReauthRequired(RuntimeError):
    """The refresh token no longer works; only the user can fix it.

    Google returns ``invalid_grant`` when a token is revoked, when the account
    password changes, or when the app sits unused past its window.  These are
    not retryable: the account is parked and the board shows a reconnect
    prompt.
    """


class VaultError(RuntimeError):
    pass


def _fernet() -> Fernet:
    key = get_settings().token_encryption_key
    if not key:
        raise VaultError(
            "SUBSTRATUM_TOKEN_ENCRYPTION_KEY is unset; refusing to store tokens in plaintext"
        )
    try:
        return Fernet(key.encode() if isinstance(key, str) else key)
    except (ValueError, TypeError) as exc:
        raise VaultError(f"token encryption key is not a valid Fernet key: {exc}") from exc


def encrypt_token(plaintext: str) -> bytes:
    return _fernet().encrypt(plaintext.encode())


def decrypt_token(ciphertext: bytes) -> str:
    try:
        return _fernet().decrypt(ciphertext).decode()
    except InvalidToken as exc:
        # Wrong key, or tampered data. Never fall back to treating the bytes as
        # plaintext -- that would turn a key rotation mistake into a silent leak.
        raise VaultError("stored token could not be decrypted with the configured key") from exc


@dataclass
class AccessToken:
    value: str
    expires_at: float

    @property
    def expired(self) -> bool:
        return time.time() >= self.expires_at - _EXPIRY_SKEW_SECONDS


class TokenVault:
    """Mints access tokens, caching them for their lifetime."""

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(timeout=20.0)
        self._cache: dict[int, AccessToken] = {}

    async def access_token(self, session: AsyncSession, account: Account) -> str:
        cached = self._cache.get(account.id)
        if cached and not cached.expired:
            return cached.value

        if not account.encrypted_refresh_token:
            raise ReauthRequired(f"account {account.email_address} has no stored refresh token")

        refresh_token = decrypt_token(account.encrypted_refresh_token)
        token = await self._refresh(session, account, refresh_token)
        self._cache[account.id] = token
        return token.value

    async def _refresh(
        self, session: AsyncSession, account: Account, refresh_token: str
    ) -> AccessToken:
        settings = get_settings()
        response = await self._client.post(
            TOKEN_URL,
            data={
                "client_id": settings.gmail_client_id,
                "client_secret": settings.gmail_client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )

        if response.status_code == 400:
            error = response.json().get("error", "")
            if error == "invalid_grant":
                # Revoked, password changed, or expired. Park the account so
                # ingestion stops cleanly instead of erroring on every message.
                await repo.mark_needs_reauth(session, account.id)
                self._cache.pop(account.id, None)
                log.warning("refresh rejected; account parked", account_id=account.id)
                raise ReauthRequired(f"google rejected the refresh token: {error}")

        if response.status_code >= 400:
            # Transient (5xx, rate limit): leave the account active so a retry
            # can succeed rather than forcing the user to reconnect.
            raise VaultError(f"token refresh failed: {response.status_code} {response.text[:200]}")

        payload = response.json()
        return AccessToken(
            value=payload["access_token"],
            expires_at=time.time() + int(payload.get("expires_in", 3600)),
        )

    def forget(self, account_id: int) -> None:
        self._cache.pop(account_id, None)

    async def aclose(self) -> None:
        await self._client.aclose()
