"""Postgres DSN resolution and driver scheme normalization helpers."""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

DEFAULT_BLACKBOARD_DSN = "postgresql://foundry:foundry_local_dev@127.0.0.1:5433/foundry_blackboard"

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ASYNCPG_STRIP_PARAMS = frozenset({"sslmode", "channel_binding", "pgbouncer"})


def resolve_dsn(dsn: str | None = None) -> str:
    """Resolve Postgres DSN from explicit argument, cloud/env vars, or local default."""
    return (
        dsn
        or os.environ.get("FOUNDRY_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or os.environ.get("POSTGRES_URL")
        or DEFAULT_BLACKBOARD_DSN
    )


def resolve_unpooled_dsn(dsn: str | None = None) -> str:
    """Resolve direct non-pooled Postgres DSN for Alembic migrations and LISTEN/NOTIFY."""
    return (
        dsn
        or os.environ.get("FOUNDRY_DATABASE_URL_UNPOOLED")
        or os.environ.get("DATABASE_URL_UNPOOLED")
        or os.environ.get("POSTGRES_URL_NON_POOLING")
        or resolve_dsn(None)
    )


def _normalize_base_scheme(dsn: str) -> str:
    if dsn.startswith("postgres://"):
        return "postgresql://" + dsn[len("postgres://") :]
    if dsn.startswith("postgresql+asyncpg://"):
        return "postgresql://" + dsn[len("postgresql+asyncpg://") :]
    if dsn.startswith("postgresql+psycopg://"):
        return "postgresql://" + dsn[len("postgresql+psycopg://") :]
    return dsn


def is_local_docker_dsn(dsn: str) -> bool:
    """Return True only when `dsn` targets Foundry's local Docker Compose Postgres (:5433)."""
    if dsn == DEFAULT_BLACKBOARD_DSN:
        return True
    parts = urlsplit(_normalize_base_scheme(dsn))
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    return host in _LOCAL_HOSTS and port == 5433


def is_pooled_dsn(dsn: str) -> bool:
    """Return True when `dsn` targets PgBouncer / Neon transaction pooler."""
    parts = urlsplit(_normalize_base_scheme(dsn))
    host = (parts.hostname or "").lower()
    if "-pooler." in host or host.endswith("-pooler"):
        return True
    for key, val in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() == "pgbouncer" and val.lower() in {"1", "true", "yes"}:
            return True
    return False


def _prepare_asyncpg_components(
    dsn: str,
    *,
    scheme: str,
) -> tuple[str, dict[str, Any]]:
    normalized = _normalize_base_scheme(dsn)
    parts = urlsplit(normalized)
    host = (parts.hostname or "").lower()
    sslmode: str | None = None
    kept_params: list[tuple[str, str]] = []
    for key, val in parse_qsl(parts.query, keep_blank_values=True):
        lower_key = key.lower()
        if lower_key == "sslmode":
            sslmode = val.strip().lower()
        if lower_key in _ASYNCPG_STRIP_PARAMS:
            continue
        kept_params.append((key, val))

    connect_args: dict[str, Any] = {}
    if sslmode in {"require", "verify-ca", "verify-full"} or (
        not sslmode and host.endswith(".neon.tech")
    ):
        connect_args["ssl"] = True
    if is_pooled_dsn(dsn):
        connect_args["statement_cache_size"] = 0

    cleaned_query = urlencode(kept_params, doseq=True)
    rebuilt = urlunsplit((scheme, parts.netloc, parts.path, cleaned_query, parts.fragment))
    return rebuilt, connect_args


def prepare_asyncpg_dsn_and_connect_args(dsn: str) -> tuple[str, dict[str, Any]]:
    """Return `(postgresql+asyncpg://..., connect_args)` safe for Neon & PgBouncer."""
    return _prepare_asyncpg_components(dsn, scheme="postgresql+asyncpg")


def prepare_raw_asyncpg_dsn_and_kwargs(dsn: str) -> tuple[str, dict[str, Any]]:
    """Return `(postgresql://..., kwargs)` safe for `asyncpg.connect(...)`."""
    return _prepare_asyncpg_components(dsn, scheme="postgresql")


def to_sqlalchemy_async_dsn(dsn: str) -> str:
    """Return a SQLAlchemy asyncpg DSN (`postgresql+asyncpg://...`)."""
    base = _normalize_base_scheme(dsn)
    if base.startswith("postgresql://"):
        return "postgresql+asyncpg://" + base[len("postgresql://") :]
    return base


def to_sqlalchemy_sync_dsn(dsn: str) -> str:
    """Return a SQLAlchemy psycopg v3 sync DSN (`postgresql+psycopg://...`)."""
    base = _normalize_base_scheme(dsn)
    if base.startswith("postgresql://"):
        return "postgresql+psycopg://" + base[len("postgresql://") :]
    return base


def to_psycopg_dsn(dsn: str) -> str:
    """Return a plain `postgresql://...` DSN suitable for psycopg & asyncpg raw connections."""
    return _normalize_base_scheme(dsn)


to_asyncpg_dsn = to_psycopg_dsn
