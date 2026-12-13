"""Runtime selection & construction of SandboxProvider backends (zero-Docker friendly)."""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping
from typing import Literal

from foundry.config.schemas import RuntimeConfig
from foundry.sandbox.docker_provider import LocalDockerProvider
from foundry.sandbox.modal_provider import ModalSandboxConfig, ModalSandboxProvider
from foundry.sandbox.protocol import SandboxError, SandboxProvider
from foundry.sandbox.semaphore import HeavyExecSemaphore

SandboxBackendName = Literal["modal", "docker", "replay_mock", "unconfigured"]


def is_modal_configured(env: Mapping[str, str] | None = None) -> bool:
    """Return True when both MODAL_TOKEN_ID and MODAL_TOKEN_SECRET are present."""
    source = os.environ if env is None else env
    return bool(
        source.get("MODAL_TOKEN_ID", "").strip() and source.get("MODAL_TOKEN_SECRET", "").strip()
    )


def sandbox_db_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return ephemeral test/runtime DB env vars for cloud sandboxes (zero API secrets)."""
    source = os.environ if env is None else env
    db_url = (
        source.get("FOUNDRY_SANDBOX_DATABASE_URL", "").strip()
        or "sqlite+aiosqlite:////tmp/foundry_test.db"
    )
    return {
        "DATABASE_URL": db_url,
        "TEST_DATABASE_URL": db_url,
    }


def detect_sandbox_backend(
    mode: str = "auto",
    *,
    env: Mapping[str, str] | None = None,
    docker_available: bool | None = None,
) -> SandboxBackendName:
    """Determine which sandbox backend should be active without importing agent packages."""
    source = os.environ if env is None else env
    raw_mode = mode.strip().lower()
    if raw_mode == "auto":
        env_override = source.get("FOUNDRY_SANDBOX_PROVIDER", "").strip().lower()
        if env_override in {"modal", "docker", "replay-mock", "replay_mock"}:
            raw_mode = env_override

    if raw_mode in {"replay-mock", "replay_mock"}:
        return "replay_mock"
    if raw_mode == "modal":
        return "modal" if is_modal_configured(source) else "unconfigured"
    if raw_mode == "docker":
        has_docker = (
            shutil.which("docker") is not None if docker_available is None else docker_available
        )
        return "docker" if has_docker else "unconfigured"

    # auto: prefer Modal cloud sandboxes when configured; fallback to optional local Docker
    if is_modal_configured(source):
        return "modal"
    has_docker = (
        shutil.which("docker") is not None if docker_available is None else docker_available
    )
    if has_docker:
        return "docker"
    return "unconfigured"


def resolve_sandbox_provider(
    mode: str = "auto",
    *,
    runtime_cfg: RuntimeConfig,
    semaphore: HeavyExecSemaphore | None = None,
    env: Mapping[str, str] | None = None,
    modal_cfg: ModalSandboxConfig | None = None,
) -> SandboxProvider:
    """Instantiate the configured concrete SandboxProvider (`modal` or optional `docker`)."""
    sem = semaphore or HeavyExecSemaphore(runtime_cfg.max_heavy_exec_slots)
    source = os.environ if env is None else env
    raw_mode = mode.strip().lower()
    if raw_mode == "auto":
        env_override = source.get("FOUNDRY_SANDBOX_PROVIDER", "").strip().lower()
        if env_override:
            raw_mode = env_override

    if raw_mode in {"replay-mock", "replay_mock"}:
        raise SandboxError(
            "replay-mock provider belongs to CLI/test harness (--replay); "
            "cannot be instantiated via generic resolve_sandbox_provider."
        )

    backend = detect_sandbox_backend(raw_mode, env=source)
    if backend == "modal":
        return ModalSandboxProvider(
            runtime_cfg,
            sem,
            modal_cfg=modal_cfg or ModalSandboxConfig.from_env(source),
        )
    if backend == "docker":
        return LocalDockerProvider(runtime_cfg, sem)

    if raw_mode == "modal":
        raise SandboxError(
            "Modal sandbox selected, but MODAL_TOKEN_ID / MODAL_TOKEN_SECRET are not set."
        )
    if raw_mode == "docker":
        raise SandboxError("Docker sandbox selected, but 'docker' binary was not found on PATH.")
    raise SandboxError(
        "No sandbox provider is configured. Set MODAL_TOKEN_ID + MODAL_TOKEN_SECRET for Modal "
        "cloud sandboxes, or enable optional Docker Engine."
    )
