"""Cloud ASGI factory (`uvicorn foundry.api.server:create_cloud_app --factory`)."""

from __future__ import annotations

import os
from typing import Literal

from fastapi import FastAPI

from foundry.api.app import create_app
from foundry.api.auth import AuthProvider, ClerkJwtAuthProvider, LocalAuthProvider
from foundry.api.orchestrator import RunOrchestrationService
from foundry.api.state import DaemonState
from foundry.api.user_store import DatabaseUserStore, UserConfigStore
from foundry.blackboard import (
    BlackboardDB,
    EventDispatcher,
    EventRelay,
    PostgresBlackboardRepository,
    resolve_dsn,
    resolve_unpooled_dsn,
)
from foundry.config.loader import default_foundry_config
from foundry.decisions import DecisionService
from foundry.sandbox import (
    HeavyExecSemaphore,
    ModalSandboxConfig,
    ModalSandboxProvider,
    SandboxProvider,
    detect_sandbox_backend,
    is_modal_configured,
)
from foundry.sandbox.factory import SandboxBackendName
from foundry.security.vault import ServerSecretCipher

_DEFAULT_DEV_ORIGINS = [
    "http://127.0.0.1:4200",
    "http://localhost:4200",
    "http://127.0.0.1:5173",
    "http://localhost:5173",
]


def _parse_cors_origins() -> list[str]:
    origins = list(_DEFAULT_DEV_ORIGINS)
    raw = os.environ.get("FOUNDRY_CORS_ORIGINS", "")
    for part in raw.split(","):
        cleaned = part.strip().rstrip("/")
        if cleaned and cleaned not in origins:
            origins.append(cleaned)
    return origins


def _parse_cors_origin_regex() -> str | None:
    raw = os.environ.get("FOUNDRY_CORS_ORIGIN_REGEX")
    if raw is None:
        return r"^https://[a-z0-9-]+\.vercel\.app$"
    cleaned = raw.strip()
    if cleaned.lower() in {"", "none", "false"}:
        return None
    return cleaned


def create_cloud_app() -> FastAPI:
    """Build the Render/cloud FastAPI application purely from environment variables."""
    dsn = resolve_dsn()
    unpooled_dsn = resolve_unpooled_dsn()
    db = BlackboardDB(dsn)
    repo = PostgresBlackboardRepository(db)
    dispatcher = EventDispatcher(repo)
    relay = EventRelay(repo, dispatcher)
    decisions = DecisionService(repo)

    raw_storage = os.environ.get("FOUNDRY_STORAGE_MODE", "").strip().lower()
    storage_mode: Literal["local", "db"] = "local" if raw_storage == "local" else "db"
    user_store: UserConfigStore | None = None
    if storage_mode == "db":
        user_store = DatabaseUserStore(
            repo=repo,
            cipher=ServerSecretCipher(),
            default_project_name=os.environ.get("FOUNDRY_DEFAULT_PROJECT", "foundr-app"),
        )

    raw_auth = os.environ.get("FOUNDRY_AUTH_MODE", "").strip().lower()
    has_clerk_env = bool(os.environ.get("CLERK_JWKS_URL") or os.environ.get("CLERK_ISSUER"))
    auth_mode: Literal["local", "clerk"] = (
        "clerk" if (raw_auth == "clerk" or (not raw_auth and has_clerk_env)) else "local"
    )
    auth_provider: AuthProvider
    if auth_mode == "clerk":
        auth_provider = ClerkJwtAuthProvider(
            jwks_url=os.environ.get("CLERK_JWKS_URL"),
            issuer=os.environ.get("CLERK_ISSUER"),
            audience=os.environ.get("CLERK_AUDIENCE"),
        )
    else:
        auth_provider = LocalAuthProvider()

    auto_migrate = os.environ.get("FOUNDRY_AUTO_MIGRATE", "1").strip().lower() in {
        "1",
        "true",
        "yes",
    }

    sandbox_mode = os.environ.get("FOUNDRY_SANDBOX_PROVIDER", "auto").strip().lower() or "auto"
    modal_cfg = ModalSandboxConfig.from_env()
    sandbox_provider_name: SandboxBackendName = detect_sandbox_backend(
        sandbox_mode,
        docker_available=False,
    )
    sandbox_provider: SandboxProvider | None = None
    if sandbox_provider_name == "modal" and is_modal_configured():
        global_cfg = default_foundry_config()
        sandbox_provider = ModalSandboxProvider(
            global_cfg.runtime,
            HeavyExecSemaphore(global_cfg.runtime.max_heavy_exec_slots),
            modal_cfg=modal_cfg,
        )

    raw_max_previews = os.environ.get("FOUNDRY_MAX_PREVIEW_SANDBOXES", "").strip()
    max_preview_sandboxes = int(raw_max_previews) if raw_max_previews.isdigit() else 4
    raw_max_runs = os.environ.get("FOUNDRY_MAX_CONCURRENT_RUNS", "").strip()
    max_concurrent_runs = int(raw_max_runs) if raw_max_runs.isdigit() else 4

    async def _on_startup() -> None:
        if auto_migrate:
            await db.migrate()

    async def _on_shutdown() -> None:
        await db.aclose()

    state = DaemonState(
        repo=repo,
        dispatcher=dispatcher,
        relay=relay,
        decisions=decisions,
        listen_dsn=unpooled_dsn,
        start_relay_in_lifespan=True,
        storage_mode=storage_mode,
        user_store=user_store,
        auth_mode=auth_mode,
        auth_provider=auth_provider,
        cors_origins=_parse_cors_origins(),
        cors_origin_regex=_parse_cors_origin_regex(),
        sandbox_provider_name=sandbox_provider_name,
        sandbox_provider=sandbox_provider,
        modal_app_name=modal_cfg.app_name,
        max_active_preview_sandboxes=max(1, max_preview_sandboxes),
        checkpoint_dsn=unpooled_dsn,
        on_startup=_on_startup,
        on_shutdown=_on_shutdown,
    )
    state.orchestrator = RunOrchestrationService(
        state,
        max_concurrent_runs=max(1, max_concurrent_runs),
    )
    return create_app(state)
