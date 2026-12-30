"""ACP (Agent Client Protocol) JSON-RPC 2.0 contracts and client protocol."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field


class ACPError(Exception):
    """Raised when an ACP stdio subprocess fails, times out, or violates protocol."""


class ACPServerConfig(BaseModel):
    """Static descriptor for a local, unmodified official ACP agent CLI binary."""

    id: str
    label: str
    command: list[str]
    family: str
    description: str
    install_hint: str
    auth_note: str
    supports_mcp: bool = True


class ACPServerStatus(ACPServerConfig):
    """ACP server config enriched with local executable detection status."""

    installed: bool = False
    binary_path: str | None = None
    available_in_current_mode: bool = True


class ACPInitializeResult(BaseModel):
    """Parsed response returned by the ACP `initialize` handshake."""

    protocol_version: int = 1
    server_name: str | None = None
    server_version: str | None = None
    capabilities: dict[str, Any] = Field(default_factory=dict)


class ACPSessionUpdate(BaseModel):
    """Single streamed `session/update` notification emitted by an ACP worker."""

    session_id: str
    kind: str
    text: str = ""
    tool_name: str | None = None
    tool_status: str | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


class ACPPermissionRequest(BaseModel):
    """Inbound `session/request_permission` request sent by an ACP worker."""

    request_id: int | str
    session_id: str
    tool_name: str
    title: str = ""
    kind: str = ""
    paths: list[str] = Field(default_factory=list)
    command: str | None = None
    options: list[dict[str, Any]] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)


class ACPPermissionDecision(BaseModel):
    """Policy decision returned to an ACP worker for `session/request_permission`."""

    allowed: bool
    option_id: str | None = None
    reason: str = ""


class ACPPromptResult(BaseModel):
    """Final result collected after an ACP `session/prompt` turn completes."""

    session_id: str
    stop_reason: str = "end_turn"
    text: str = ""
    updates: list[ACPSessionUpdate] = Field(default_factory=list)
    denied_permissions: list[str] = Field(default_factory=list)


ACPUpdateCallback = Callable[[ACPSessionUpdate], Awaitable[None]]
ACPPermissionCallback = Callable[[ACPPermissionRequest], Awaitable[ACPPermissionDecision]]


@runtime_checkable
class ACPClientProtocol(Protocol):
    """Typed boundary for speaking ACP JSON-RPC 2.0 to a local agent subprocess."""

    async def start(self) -> None: ...

    async def initialize(self, *, timeout_s: float = 15.0) -> ACPInitializeResult: ...

    async def new_session(
        self,
        cwd: Path,
        *,
        mcp_servers: Sequence[dict[str, Any]] = (),
        timeout_s: float = 15.0,
    ) -> str: ...

    async def prompt(
        self,
        session_id: str,
        text: str,
        *,
        on_update: ACPUpdateCallback | None = None,
        on_permission: ACPPermissionCallback | None = None,
        timeout_s: float = 600.0,
    ) -> ACPPromptResult: ...

    async def aclose(self) -> None: ...
