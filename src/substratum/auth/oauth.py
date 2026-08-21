"""The two Google OAuth flows.

They are deliberately separate clients and separate consents:

* **Sign-in** (``openid email profile``) establishes who is at the browser.
* **Gmail** (``gmail.readonly``, offline) grants mailbox access.

Keeping them apart means a lapsed or revoked mailbox consent still leaves the
user able to sign in -- which is the only way they can reach the button that
reconnects it.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from ..config import get_settings
from ..gmail.client import READONLY_SCOPE

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"

SIGNIN_SCOPES = "openid email profile"


@dataclass
class GoogleIdentity:
    email: str
    name: str | None


@dataclass
class GmailGrant:
    email: str
    refresh_token: str
    granted_scopes: list[str]


def new_state() -> str:
    return secrets.token_urlsafe(32)


def signin_url(state: str) -> str:
    settings = get_settings()
    return f"{AUTH_URL}?" + urlencode({
        "client_id": settings.signin_client_id,
        "redirect_uri": f"{settings.public_base_url}/auth/callback",
        "response_type": "code",
        "scope": SIGNIN_SCOPES,
        "state": state,
        "prompt": "select_account",
    })


def gmail_consent_url(state: str) -> str:
    settings = get_settings()
    return f"{AUTH_URL}?" + urlencode({
        "client_id": settings.gmail_client_id,
        "redirect_uri": f"{settings.public_base_url}/auth/gmail/callback",
        "response_type": "code",
        "scope": READONLY_SCOPE,
        "state": state,
        # offline + consent is what actually returns a refresh token; without
        # `prompt=consent` Google omits it on re-authorisation.
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "false",
    })


async def exchange_signin_code(code: str, client: httpx.AsyncClient) -> GoogleIdentity:
    settings = get_settings()
    tokens = await _exchange(
        client,
        code=code,
        client_id=settings.signin_client_id,
        client_secret=settings.signin_client_secret,
        redirect_uri=f"{settings.public_base_url}/auth/callback",
    )
    response = await client.get(
        USERINFO_URL, headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    response.raise_for_status()
    info = response.json()
    if not info.get("email_verified", True):
        raise PermissionError("google account has an unverified email address")
    return GoogleIdentity(email=info["email"].lower(), name=info.get("name"))


async def exchange_gmail_code(code: str, client: httpx.AsyncClient) -> GmailGrant:
    settings = get_settings()
    tokens = await _exchange(
        client,
        code=code,
        client_id=settings.gmail_client_id,
        client_secret=settings.gmail_client_secret,
        redirect_uri=f"{settings.public_base_url}/auth/gmail/callback",
    )

    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        # Google only returns this with access_type=offline AND prompt=consent.
        # Without it the grant is useless the moment the access token expires,
        # so fail loudly now rather than an hour from now.
        raise PermissionError(
            "Google returned no refresh token. Revoke Substratum's access at "
            "https://myaccount.google.com/permissions and connect again."
        )

    granted = (tokens.get("scope") or "").split()
    if READONLY_SCOPE not in granted:
        raise PermissionError(f"gmail.readonly was not granted; got {granted}")

    identity = await _identity_from_gmail_token(tokens["access_token"], client)
    return GmailGrant(email=identity, refresh_token=refresh_token, granted_scopes=granted)


async def _identity_from_gmail_token(access_token: str, client: httpx.AsyncClient) -> str:
    """Ask Gmail which mailbox this grant is actually for.

    The user can pick a different account on the consent screen than the one
    they signed in with; binding the grant to the wrong mailbox would sync
    someone else's mail into this board.
    """
    response = await client.get(
        "https://gmail.googleapis.com/gmail/v1/users/me/profile",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    response.raise_for_status()
    return response.json()["emailAddress"].lower()


async def _exchange(client: httpx.AsyncClient, **params: str | None) -> dict:
    response = await client.post(TOKEN_URL, data={**params, "grant_type": "authorization_code"})
    if response.status_code >= 400:
        raise PermissionError(f"code exchange failed: {response.status_code} {response.text[:200]}")
    return response.json()
