"""Supabase JWT auth.

`get_current_user` validates a Bearer token against Supabase's JWKS endpoint
(cached for 1 hour), extracts identity + org claims, and returns a `CurrentUser`
DTO that downstream dependencies (notably `get_db_with_tenant_context`) consume.

Custom claims expected on the JWT:
    - sub        Supabase user id
    - email      verified email
    - org_id     uuid string of the user's organization
    - allowed_project_ids  optional comma-separated list (or list) of uuids

If `org_id` is absent we 403 — a token without an org cannot scope RLS.
"""

from __future__ import annotations

import time
import unicodedata
import uuid
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated

import httpx
from fastapi import Depends, Header, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import jwt
from jose.exceptions import JWTError

from app.core.config import get_settings

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="auth/login", auto_error=False)

_JWKS_TTL_SECONDS = 3600


@dataclass(frozen=True)
class CurrentUser:
    user_id: str
    email: str
    org_id: uuid.UUID
    allowed_project_ids: list[uuid.UUID]
    raw_claims: dict


@lru_cache(maxsize=1)
def _jwks_cache_state() -> dict:
    """Mutable holder so we can refresh inside the lru_cache slot."""
    return {"keys": None, "fetched_at": 0.0}


def _supabase_jwks_url() -> str:
    settings = get_settings()
    if not settings.supabase_url:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SUPABASE_URL not configured",
        )
    return f"{settings.supabase_url.rstrip('/')}/auth/v1/.well-known/jwks.json"


def _fetch_jwks() -> dict:
    state = _jwks_cache_state()
    now = time.monotonic()
    if state["keys"] is not None and (now - state["fetched_at"]) < _JWKS_TTL_SECONDS:
        return state["keys"]
    url = _supabase_jwks_url()
    response = httpx.get(url, timeout=5.0)
    response.raise_for_status()
    state["keys"] = response.json()
    state["fetched_at"] = now
    return state["keys"]


def _decode_with_supabase_secret(token: str) -> dict:
    """Decode legacy HS256 Supabase JWTs using the project secret.

    Supabase still issues HS256 tokens by default; JWKS asymmetric keys are
    opt-in. Try the JWT secret first since it's the common path.
    """
    settings = get_settings()
    secret = settings.supabase_service_key or settings.jwt_secret
    return jwt.decode(
        token,
        secret,
        algorithms=[settings.jwt_algorithm or "HS256"],
        options={"verify_aud": False},
    )


def _decode_with_jwks(token: str) -> dict:
    jwks = _fetch_jwks()
    headers = jwt.get_unverified_header(token)
    kid = headers.get("kid")
    key = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
    if key is None:
        raise JWTError("no matching JWK for kid")
    return jwt.decode(
        token,
        key,
        algorithms=[headers.get("alg", "RS256")],
        options={"verify_aud": False},
    )


def _decode_token(token: str) -> dict:
    try:
        return _decode_with_supabase_secret(token)
    except JWTError:
        try:
            return _decode_with_jwks(token)
        except (JWTError, HTTPException, httpx.HTTPError) as exc:
            # Re-raise as JWTError so the caller maps to 401, not 500.
            raise JWTError(str(exc)) from exc


@dataclass(frozen=True)
class TokenIdentity:
    """Decoded Supabase identity without requiring an org binding (for bootstrap)."""

    user_id: str
    email: str
    email_verified: bool = False
    full_name: str | None = None


def _display_name(metadata: object) -> str | None:
    """User-editable metadata is display text only, never an authorization signal."""
    name = metadata.get("full_name") if isinstance(metadata, dict) else None
    if not isinstance(name, str):
        return None
    visible = "".join(" " if unicodedata.category(c).startswith("C") else c for c in name)
    return " ".join(visible.split())[:200].rstrip() or None


async def _resolve_org_from_db(
    supabase_user_id: str, selected: uuid.UUID | None = None,
) -> tuple[uuid.UUID, list[uuid.UUID]] | None:
    """Look up the user's org by their Supabase id when the JWT has no org_id
    claim. The `users` table is not under RLS so a plain session works. Returns
    (org_id, allowed_project_ids) or None if the user isn't provisioned yet."""
    try:
        from sqlalchemy import select

        from app.core.db import async_session_factory
        from app.models import User

        async with async_session_factory() as session:
            row = (
                await session.execute(
                    select(User.org_id, User.allowed_project_ids).where(
                        User.supabase_user_id == supabase_user_id,
                        User.org_id == selected if selected else User.is_primary.is_(True),
                    )
                )
            ).one_or_none()
        if row is None:
            return None
        allowed = _parse_uuid_list(row.allowed_project_ids)
        return row.org_id, allowed
    except Exception:
        # DB unavailable → fall through to the no-org 403 path.
        return None


def _parse_uuid_list(value: object) -> list[uuid.UUID]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [s.strip() for s in value.split(",") if s.strip()]
    elif isinstance(value, list):
        items = [str(s).strip() for s in value if s]
    else:
        return []
    out: list[uuid.UUID] = []
    for item in items:
        try:
            out.append(uuid.UUID(item))
        except ValueError:
            continue
    return out


async def get_current_user(
    token: str | None = Depends(oauth2_scheme),
    selected_org: Annotated[str | None, Header(alias="X-Insyta-Org")] = None,
) -> CurrentUser:
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        claims = _decode_token(token)
    except JWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid token: {exc}",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    user_id = claims.get("sub")
    email = claims.get("email")
    org_id_str = claims.get("org_id") or claims.get("app_metadata", {}).get("org_id")
    if not user_id or not email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing required claims (sub/email)",
        )
    if selected_org is not None or not org_id_str:
        try:
            selected = uuid.UUID(selected_org) if selected_org is not None else None
        except ValueError as exc:
            raise HTTPException(403, "Organización no disponible.") from exc
        resolved = await _resolve_org_from_db(str(user_id), selected)
        if selected is not None and resolved is None:
            raise HTTPException(403, "Organización no disponible.")
        if resolved is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Token has no org_id claim — user not bound to an organization",
            )
        org_id, allowed = resolved
        return CurrentUser(
            user_id=str(user_id),
            email=str(email),
            org_id=org_id,
            allowed_project_ids=allowed,
            raw_claims=claims,
        )
    try:
        org_id = uuid.UUID(str(org_id_str))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Token org_id is not a valid uuid",
        ) from exc

    allowed = _parse_uuid_list(
        claims.get("allowed_project_ids")
        or claims.get("app_metadata", {}).get("allowed_project_ids")
    )

    return CurrentUser(
        user_id=str(user_id),
        email=str(email),
        org_id=org_id,
        allowed_project_ids=allowed,
        raw_claims=claims,
    )


async def get_token_identity(
    token: str | None = Depends(oauth2_scheme),
) -> TokenIdentity:
    """Decode the Supabase JWT to (user_id, email) WITHOUT requiring an org.

    Used by the bootstrap endpoint, which provisions the org+user the first
    time a freshly-signed-up Supabase user hits the API.
    """
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        claims = _decode_token(token)
    except JWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid token: {exc}",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    user_id = claims.get("sub")
    email = claims.get("email")
    if not user_id or not email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing required claims (sub/email)",
        )
    return TokenIdentity(
        user_id=str(user_id),
        email=str(email),
        full_name=_display_name(claims.get("user_metadata")),
        # Only issuer-controlled claims may confirm the email.
        email_verified=claims.get("email_verified") is True and not claims.get("is_anonymous"),
    )


def has_project_access(user, project_id: uuid.UUID) -> bool:
    """Call after checking the user's organization against the project."""
    return user.role in {"owner", "admin"} or project_id in _parse_uuid_list(
        user.allowed_project_ids
    )
