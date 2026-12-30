"""Shared DaemonState container bound to FastAPI `app.state`."""

from __future__ import annotations

import contextlib
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from foundry.api.auth import AuthProvider, LocalAuthProvider
from foundry.api.user_store import LocalFileUserStore, UserConfigStore
from foundry.blackboard.events import EventDispatcher, EventRelay
from foundry.blackboard.repository import BlackboardRepository
from foundry.config.loader import CONFIG_DIR_DEFAULT
from foundry.decisions.service import DecisionService
from foundry.sandbox.factory import SandboxBackendName
from foundry.sandbox.protocol import Sandbox, SandboxProvider

if TYPE_CHECKING:
    from foundry.api.orchestrator import RunOrchestrationService


@dataclass
class DaemonState:
    """In-process dependencies for Foundry HTTP API, WebSockets, and Dashboard v0.5."""

    repo: BlackboardRepository
    dispatcher: EventDispatcher
    relay: EventRelay
    decisions: DecisionService
    config_dir: Path = CONFIG_DIR_DEFAULT
    project_dir: Path = field(default_factory=Path.cwd)
    dashboard_dir: Path | None = None
    listen_dsn: str | None = None
    preview_urls: dict[str, dict[str, str]] = field(default_factory=dict)
    default_local_preview_url: str = "http://127.0.0.1:5173"
    start_relay_in_lifespan: bool = False
    vault_passphrase: str | None = None
    storage_mode: Literal["local", "db"] = "local"
    user_store: UserConfigStore | None = None
    auth_mode: Literal["local", "clerk"] = "local"
    auth_provider: AuthProvider | None = None
    cors_origins: list[str] = field(
        default_factory=lambda: [
            "http://127.0.0.1:4200",
            "http://localhost:4200",
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        ]
    )
    cors_origin_regex: str | None = None
    sandbox_provider_name: SandboxBackendName = "unconfigured"
    sandbox_provider: SandboxProvider | None = None
    modal_app_name: str | None = None
    active_preview_sandboxes: dict[str, Sandbox] = field(default_factory=dict)
    preview_workspace_dirs: dict[str, Path] = field(default_factory=dict)
    max_active_preview_sandboxes: int = 4
    checkpoint_dsn: str | None = None
    default_repo_path: Path | None = None
    blackboard_backend: Literal["sqlite", "postgres", "json", "memory"] = "memory"
    orchestrator: RunOrchestrationService | None = None
    on_startup: Callable[[], Awaitable[None]] | None = None
    on_shutdown: Callable[[], Awaitable[None]] | None = None

    def _set_vault_passphrase(self, value: str | None) -> None:
        self.vault_passphrase = value

    def resolve_user_store(self) -> UserConfigStore:
        """Return the active UserConfigStore (defaults to local YAML + CredentialVault)."""
        if self.user_store is not None:
            return self.user_store
        return LocalFileUserStore(
            config_dir=self.config_dir,
            project_dir=self.project_dir,
            get_passphrase=lambda: self.vault_passphrase,
            set_passphrase=self._set_vault_passphrase,
        )

    def resolve_auth_provider(self) -> AuthProvider:
        """Return active AuthProvider (defaults to LocalAuthProvider)."""
        if self.auth_provider is not None:
            return self.auth_provider
        return LocalAuthProvider()

    async def cleanup_preview_sandbox(self, run_id: str) -> None:
        """Destroy an active preview sandbox and remove its staged temporary workspace."""
        sbx = self.active_preview_sandboxes.pop(run_id, None)
        if sbx is not None and self.sandbox_provider is not None:
            with contextlib.suppress(Exception):
                await self.sandbox_provider.destroy(sbx)
        ws_dir = self.preview_workspace_dirs.pop(run_id, None)
        if ws_dir is not None and ws_dir.exists():
            with contextlib.suppress(OSError):
                shutil.rmtree(ws_dir)

    async def cleanup_preview_sandboxes(self) -> None:
        """Destroy all active preview sandboxes cleanly on daemon shutdown."""
        for run_id in list(self.active_preview_sandboxes):
            await self.cleanup_preview_sandbox(run_id)
        for run_id in list(self.preview_workspace_dirs):
            await self.cleanup_preview_sandbox(run_id)
