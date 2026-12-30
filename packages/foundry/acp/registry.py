"""Built-in catalog of official, unmodified local ACP agent CLI runtimes (A7-2)."""

from __future__ import annotations

import shutil

from foundry.acp.protocol import ACPServerConfig, ACPServerStatus

ACP_SERVER_CATALOG: tuple[ACPServerConfig, ...] = (
    ACPServerConfig(
        id="antigravity",
        label="Google Antigravity (agy acp)",
        command=["agy", "acp"],
        family="google",
        description="Official Antigravity coding agent over stdio ACP.",
        install_hint="Install Google Antigravity CLI (`agy`) and sign in via Google OAuth.",
        auth_note=(
            "Runs the unmodified official `agy acp` binary using native Google OAuth "
            "sign-in (single-user local mode; Foundry never reads OAuth tokens)."
        ),
    ),
    ACPServerConfig(
        id="gemini_cli",
        label="Gemini CLI (ACP)",
        command=["gemini", "--experimental-acp"],
        family="google",
        description="Official Gemini CLI agent running over experimental stdio ACP.",
        install_hint="Install with `npm i -g @google/gemini-cli` and sign in via `gemini`.",
        auth_note="Managed directly by the official `gemini` binary (single-user local mode).",
    ),
    ACPServerConfig(
        id="claude_code_acp",
        label="Claude Code (ACP)",
        command=["claude-code-acp"],
        family="anthropic",
        description="ACP adapter for the official Claude Code agent.",
        install_hint="Install `claude-code-acp` and sign in with the official Claude Code CLI.",
        auth_note="Managed directly by the local Claude Code ACP adapter.",
    ),
    ACPServerConfig(
        id="codex_acp",
        label="OpenAI Codex (ACP)",
        command=["codex-acp"],
        family="openai",
        description="ACP adapter for the official OpenAI Codex CLI agent.",
        install_hint="Install `codex-acp` and sign in via `codex login`.",
        auth_note="Managed directly by the local Codex ACP adapter (single-user local mode).",
    ),
    ACPServerConfig(
        id="opencode",
        label="OpenCode (ACP)",
        command=["opencode", "acp"],
        family="multi",
        description="OpenCode multi-provider coding agent over stdio ACP.",
        install_hint="Install OpenCode and verify `opencode acp` is available on PATH.",
        auth_note="Provider credentials are managed locally inside OpenCode.",
    ),
    ACPServerConfig(
        id="goose",
        label="Goose (ACP)",
        command=["goose", "acp"],
        family="multi",
        description="Block Goose coding agent over stdio ACP.",
        install_hint="Install Goose CLI and verify `goose acp` is available on PATH.",
        auth_note="Provider credentials are managed locally inside Goose.",
    ),
)

_BY_ID: dict[str, ACPServerConfig] = {cfg.id: cfg for cfg in ACP_SERVER_CATALOG}


def get_acp_server(agent_id: str) -> ACPServerConfig | None:
    """Look up a built-in ACP server definition by ID."""
    return _BY_ID.get(agent_id.strip().lower())


def list_acp_servers(*, available_in_current_mode: bool = True) -> list[ACPServerStatus]:
    """Return built-in ACP server definitions enriched with local binary availability."""
    statuses: list[ACPServerStatus] = []
    for cfg in ACP_SERVER_CATALOG:
        binary_path = shutil.which(cfg.command[0]) if available_in_current_mode else None
        statuses.append(
            ACPServerStatus(
                **cfg.model_dump(),
                installed=binary_path is not None,
                binary_path=binary_path,
                available_in_current_mode=available_in_current_mode,
            )
        )
    return statuses


def resolve_acp_family(agent_id: str) -> str | None:
    """Return the model vendor family string for cross-family verification checks."""
    cfg = get_acp_server(agent_id)
    return cfg.family if cfg is not None else None
