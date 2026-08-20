"""OIDC verification for the worker's endpoints.

The worker is deployed ``--no-allow-unauthenticated``, so Cloud Run IAM is the
primary lock: only the Pub/Sub push and Cloud Tasks service accounts can invoke
it at all.  This module is the second lock, checking the token Google attaches
so that a misconfigured IAM binding does not become an open ingestion endpoint.
"""

from __future__ import annotations

import structlog
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

from ..config import get_settings

log = structlog.get_logger(__name__)

_request = google_requests.Request()


class OIDCError(PermissionError):
    pass


def verify_oidc_token(
    authorization_header: str | None,
    expected_audience: str | None = None,
    allowed_service_accounts: set[str] | None = None,
) -> dict:
    """Validate a ``Bearer <jwt>`` header from Pub/Sub or Cloud Tasks.

    Verifies Google's signature, the audience, and -- crucially -- *which*
    service account signed it.  A valid Google-issued token proves only that
    some Google caller sent it; without the issuer check, any project could
    invoke this endpoint.
    """
    if not authorization_header or not authorization_header.startswith("Bearer "):
        raise OIDCError("missing bearer token")

    token = authorization_header.removeprefix("Bearer ").strip()
    settings = get_settings()
    audience = expected_audience or settings.worker_base_url

    try:
        claims = id_token.verify_oauth2_token(token, _request, audience=audience)
    except ValueError as exc:
        raise OIDCError(f"invalid OIDC token: {exc}") from exc

    if claims.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
        raise OIDCError(f"unexpected issuer: {claims.get('iss')}")

    allowed = allowed_service_accounts or _configured_service_accounts()
    if allowed:
        email = (claims.get("email") or "").lower()
        if email not in allowed:
            raise OIDCError(f"service account {email!r} is not permitted to invoke this endpoint")
        if not claims.get("email_verified", False):
            raise OIDCError("service account email is not verified")

    return claims


def _configured_service_accounts() -> set[str]:
    settings = get_settings()
    return {
        account.lower()
        for account in (settings.pubsub_push_service_account, settings.tasks_service_account)
        if account
    }
