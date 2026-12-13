"""Pluggable authentication providers (`LocalAuthProvider`, `ClerkJwtAuthProvider`)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal, Protocol, runtime_checkable

import httpx
import jwt
from pydantic import BaseModel


class AuthError(Exception):
    """Raised when an incoming bearer token or WebSocket credential fails verification."""

    def __init__(self, detail: str = "Unauthorized", *, status_code: int = 401) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class AuthUser(BaseModel):
    """Authenticated control-plane user identity."""

    user_id: str
    email: str | None = None
    name: str | None = None
    auth_mode: Literal["local", "clerk"] = "local"


@runtime_checkable
class AuthProvider(Protocol):
    """Verifies bearer JWTs or local session tokens into an `AuthUser`."""

    async def verify_token(self, token: str) -> AuthUser: ...


def extract_bearer_token(auth_header: str | None) -> str | None:
    """Extract raw token from an `Authorization: Bearer <token>` header."""
    if not auth_header:
        return None
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


class LocalAuthProvider:
    """Zero-config local identity provider returning single-user `local`."""

    async def verify_token(self, token: str) -> AuthUser:
        del token
        return AuthUser(user_id="local", auth_mode="local")


async def _default_fetch_jwks(jwks_url: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(jwks_url)
        resp.raise_for_status()
        payload = resp.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("keys"), list):
        raise AuthError("Invalid JWKS payload from Clerk endpoint", status_code=503)
    return payload


class ClerkJwtAuthProvider:
    """Stateless RS256/ES256 JWT verifier backed by Clerk JWKS with rotation refresh."""

    def __init__(
        self,
        *,
        jwks_url: str | None = None,
        issuer: str | None = None,
        audience: str | None = None,
        cache_ttl_s: int = 3600,
        jwks_fetcher: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
    ) -> None:
        cleaned_issuer = issuer.strip().rstrip("/") if issuer and issuer.strip() else None
        cleaned_jwks = jwks_url.strip() if jwks_url and jwks_url.strip() else None
        resolved_jwks = cleaned_jwks or (
            f"{cleaned_issuer}/.well-known/jwks.json" if cleaned_issuer else None
        )
        if not resolved_jwks:
            raise ValueError(
                "CLERK_JWKS_URL or CLERK_ISSUER is required when FOUNDRY_AUTH_MODE=clerk"
            )
        self.issuer = cleaned_issuer
        self.jwks_url = resolved_jwks
        self.audience = audience.strip() if audience and audience.strip() else None
        self.cache_ttl_s = max(60, int(cache_ttl_s))
        self._fetcher = jwks_fetcher or _default_fetch_jwks
        self._lock = asyncio.Lock()
        self._jwk_set: jwt.PyJWKSet | None = None
        self._fetched_at_mono: float = 0.0

    async def _load_jwk_set(self, *, force_refresh: bool = False) -> jwt.PyJWKSet:
        async with self._lock:
            now = time.monotonic()
            if (
                not force_refresh
                and self._jwk_set is not None
                and (now - self._fetched_at_mono) < self.cache_ttl_s
            ):
                return self._jwk_set
            try:
                raw = await self._fetcher(self.jwks_url)
                jwk_set = jwt.PyJWKSet.from_dict(raw)
            except AuthError:
                raise
            except (httpx.HTTPError, ValueError, KeyError, json.JSONDecodeError) as exc:
                raise AuthError(
                    f"Unable to load JWKS keys: {exc}",
                    status_code=503,
                ) from exc
            self._jwk_set = jwk_set
            self._fetched_at_mono = time.monotonic()
            return jwk_set

    @staticmethod
    def _find_key_in_set(jwk_set: jwt.PyJWKSet, kid: str | None) -> jwt.PyJWK | None:
        if kid:
            for item in jwk_set.keys:
                if getattr(item, "key_id", None) == kid:
                    return item
            return None
        if len(jwk_set.keys) == 1:
            return jwk_set.keys[0]
        return None

    async def _get_signing_key(self, kid: str | None) -> jwt.PyJWK:
        was_stale = self._jwk_set is None
        jwk_set = await self._load_jwk_set(force_refresh=False)
        found = self._find_key_in_set(jwk_set, kid)
        if found is None and not was_stale:
            jwk_set = await self._load_jwk_set(force_refresh=True)
            found = self._find_key_in_set(jwk_set, kid)
        if found is None:
            raise AuthError("Unknown JWT signing key", status_code=401)
        return found

    async def verify_token(self, token: str) -> AuthUser:
        cleaned = token.strip()
        if cleaned.lower().startswith("bearer "):
            cleaned = cleaned[7:].strip()
        if not cleaned:
            raise AuthError("Missing authentication token", status_code=401)

        try:
            header = jwt.get_unverified_header(cleaned)
        except jwt.InvalidTokenError as exc:
            raise AuthError("Malformed authentication token header", status_code=401) from exc

        kid_val = header.get("kid")
        kid = str(kid_val) if isinstance(kid_val, str) and kid_val else None
        signing_key = await self._get_signing_key(kid)

        try:
            claims = jwt.decode(
                cleaned,
                key=signing_key.key,
                algorithms=["RS256", "ES256"],
                issuer=self.issuer,
                audience=self.audience,
                options={
                    "verify_aud": self.audience is not None,
                    "verify_iss": self.issuer is not None,
                    "require": ["sub", "exp"],
                },
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthError("Authentication token expired", status_code=401) from exc
        except jwt.InvalidTokenError as exc:
            raise AuthError(f"Invalid authentication token: {exc}", status_code=401) from exc

        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub.strip():
            raise AuthError("Token missing subject claim", status_code=401)

        email = claims.get("email")
        name = claims.get("name")
        return AuthUser(
            user_id=sub.strip(),
            email=str(email) if isinstance(email, str) and email.strip() else None,
            name=str(name) if isinstance(name, str) and name.strip() else None,
            auth_mode="clerk",
        )
