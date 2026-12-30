"""ACPImplementerWorker and ACPVerifierWorker wrapping official local ACP binaries."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from foundry.acp.client import StdioACPClient, evaluate_acp_permission
from foundry.acp.protocol import (
    ACPError,
    ACPPermissionDecision,
    ACPPermissionRequest,
    ACPServerConfig,
    ACPSessionUpdate,
)
from foundry.agents.graphs.verifier_graph import G3VerificationResult
from foundry.blackboard.events import EventRelay
from foundry.blackboard.models import TaskRecord
from foundry.blackboard.repository import BlackboardRepository
from foundry.sandbox.protocol import PackageInstallPolicy
from foundry.sandbox.workspace_sync import sync_workspace_to_worktree
from foundry.security.hardened_git import GitError, HardenedGit
from foundry.security.workspace_guard import (
    WorkspaceViolationError,
    validate_workspace_tree,
)
from foundry.verification.gates import GateRunner

_MAX_UPDATE_TEXT = 600
TestRunnerFn = Callable[[Path, Sequence[str]], Awaitable[tuple[bool, str]]]


def _truncate(text: str, limit: int = _MAX_UPDATE_TEXT) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def _build_implementer_prompt(
    task: TaskRecord,
    write_set: Sequence[str],
    contracts: dict[str, Any],
) -> str:
    acceptance_lines = "\n".join(f"- {item}" for item in task.acceptance) or "- Satisfy task spec."
    write_lines = "\n".join(f"- {p}" for p in write_set) or "- (none)"
    contracts_json = json.dumps(contracts, indent=2, sort_keys=True) if contracts else "{}"
    return (
        f"You are implementing a single task inside Foundry's contract-first control plane.\n\n"
        f"Task ID: {task.id}\n"
        f"Domain: {task.domain} | Wave: {task.wave} | Kind: {task.kind}\n"
        f"Title: {task.title}\n\n"
        f"Description:\n{task.description}\n\n"
        f"Acceptance Criteria:\n{acceptance_lines}\n\n"
        f"STRICT WRITE RESERVATION (only edit files under these paths):\n{write_lines}\n\n"
        f"Do NOT run git commands (this workspace is intentionally .git-free).\n"
        f"Do NOT modify files outside the write reservation.\n\n"
        f"Locked Contracts (exact JSON):\n```json\n{contracts_json}\n```\n"
    )


def _build_verifier_prompt(
    task: TaskRecord,
    allowed_test_paths: Sequence[str],
    contracts: dict[str, Any],
) -> str:
    acceptance_lines = "\n".join(f"- {item}" for item in task.acceptance) or "- Satisfy task spec."
    path_lines = "\n".join(f"- {p}" for p in allowed_test_paths) or "- (none)"
    contracts_json = json.dumps(contracts, indent=2, sort_keys=True) if contracts else "{}"
    return (
        f"You are Foundry's blind black-box Gate G3 Test-Writer.\n"
        f"Write black-box tests strictly against the task spec and locked contracts below.\n\n"
        f"Task: {task.title}\n"
        f"Description:\n{task.description}\n\n"
        f"Acceptance Criteria:\n{acceptance_lines}\n\n"
        f"ALLOWED TEST PATHS (only create/edit files here):\n{path_lines}\n\n"
        f"Do NOT modify implementation code or run git commands.\n\n"
        f"Locked Contracts (exact JSON):\n```json\n{contracts_json}\n```\n"
    )


class ACPImplementerWorker:
    """Executes a Layer 3 implementer task through an official stdio ACP subprocess."""

    def __init__(
        self,
        server_config: ACPServerConfig,
        *,
        repo: BlackboardRepository,
        relay: EventRelay,
        git: HardenedGit,
        write_set: Sequence[str],
        package_policy: PackageInstallPolicy | None = None,
        gate_runner: GateRunner | None = None,
        allow_infra: bool = False,
        command_override: Sequence[str] | None = None,
        timeout_s: float = 600.0,
    ) -> None:
        self._server = server_config
        self._repo = repo
        self._relay = relay
        self._git = git
        self._write_set = list(write_set)
        self._package_policy = package_policy
        self._gate_runner = gate_runner
        self._allow_infra = allow_infra
        self._command = list(command_override or server_config.command)
        self._timeout_s = timeout_s

    async def run_task(
        self,
        *,
        task: TaskRecord,
        workspace_dir: Path,
        worktree_dir: Path,
        contracts: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run ACP session in a .git-free workspace, validate, gate, and commit changes."""
        if await asyncio.to_thread((workspace_dir / ".git").exists):
            return {
                "status": "failed",
                "committed_sha": None,
                "error": (
                    "Refusing to run ACP worker: '.git' must not exist inside sandbox workspace."
                ),
            }

        prompt_text = _build_implementer_prompt(task, self._write_set, contracts or {})
        client = StdioACPClient(self._command, cwd=workspace_dir)
        denied: list[str] = []

        async def _on_update(upd: ACPSessionUpdate) -> None:
            await self._repo.emit_event(
                run_id=task.run_id,
                event_type="acp.update",
                subject_id=task.id,
                payload={
                    "task_id": task.id,
                    "agent_id": self._server.id,
                    "family": self._server.family,
                    "kind": upd.kind,
                    "text": _truncate(upd.text),
                    "tool_name": upd.tool_name,
                    "tool_status": upd.tool_status,
                },
            )
            await self._relay.flush_once()

        async def _on_permission(req: ACPPermissionRequest) -> ACPPermissionDecision:
            decision = evaluate_acp_permission(
                req,
                workspace_dir=workspace_dir,
                write_set=self._write_set,
                package_policy=self._package_policy,
                allow_infra=self._allow_infra,
            )
            if not decision.allowed:
                denied.append(decision.reason)
                await self._repo.emit_event(
                    run_id=task.run_id,
                    event_type="acp.permission_denied",
                    subject_id=task.id,
                    payload={
                        "task_id": task.id,
                        "agent_id": self._server.id,
                        "tool_name": req.tool_name,
                        "paths": list(req.paths),
                        "command": req.command,
                        "reason": decision.reason,
                    },
                )
                await self._relay.flush_once()
            return decision

        try:
            await client.start()
            await client.initialize(timeout_s=min(30.0, self._timeout_s))
            session_id = await client.new_session(
                workspace_dir,
                timeout_s=min(30.0, self._timeout_s),
            )
            result = await client.prompt(
                session_id,
                prompt_text,
                on_update=_on_update,
                on_permission=_on_permission,
                timeout_s=self._timeout_s,
            )
        except ACPError as exc:
            return {
                "status": "failed",
                "committed_sha": None,
                "denied_permissions": denied,
                "error": str(exc),
            }
        finally:
            await client.aclose()

        try:
            await asyncio.to_thread(
                validate_workspace_tree,
                workspace_dir,
                ignore_git_dir=False,
            )
            await asyncio.to_thread(
                sync_workspace_to_worktree,
                workspace_dir,
                worktree_dir,
                self._write_set,
                allow_infra=self._allow_infra,
            )
        except WorkspaceViolationError as exc:
            return {
                "status": "failed",
                "committed_sha": None,
                "stop_reason": result.stop_reason,
                "denied_permissions": denied,
                "error": str(exc),
            }

        if self._gate_runner is not None:
            report = await self._gate_runner.run_g2()
            if not report.passed:
                return {
                    "status": "failed",
                    "committed_sha": None,
                    "stop_reason": result.stop_reason,
                    "denied_permissions": denied,
                    "error": report.summary(),
                }

        try:
            changed = await self._git.status_paths(worktree_dir)
            if not changed:
                return {
                    "status": "failed",
                    "committed_sha": None,
                    "stop_reason": result.stop_reason,
                    "denied_permissions": denied,
                    "error": "ACP worker completed without modifying any reserved files.",
                }
            sha = await self._git.commit(
                worktree_dir,
                f"feat({task.id}): {task.title}",
                self._write_set,
                allow_infra=self._allow_infra,
            )
        except (GitError, WorkspaceViolationError) as exc:
            return {
                "status": "failed",
                "committed_sha": None,
                "stop_reason": result.stop_reason,
                "denied_permissions": denied,
                "error": str(exc),
            }

        return {
            "status": "passed",
            "committed_sha": sha,
            "stop_reason": result.stop_reason,
            "denied_permissions": denied,
            "text": _truncate(result.text, 2000),
            "error": None,
        }


class ACPVerifierWorker:
    """Executes cross-family black-box Gate G3 verification via a local ACP worker."""

    def __init__(
        self,
        server_config: ACPServerConfig,
        *,
        repo: BlackboardRepository,
        relay: EventRelay,
        allowed_test_paths: Sequence[str],
        git: HardenedGit | None = None,
        package_policy: PackageInstallPolicy | None = None,
        peer_implementer_family: str | None = None,
        test_runner: TestRunnerFn | None = None,
        command_override: Sequence[str] | None = None,
        timeout_s: float = 300.0,
    ) -> None:
        self._server = server_config
        self._repo = repo
        self._relay = relay
        self._allowed_test_paths = list(allowed_test_paths)
        self._git = git
        self._package_policy = package_policy
        self._peer_implementer_family = peer_implementer_family
        self._test_runner = test_runner
        self._command = list(command_override or server_config.command)
        self._timeout_s = timeout_s

    async def verify_task(
        self,
        *,
        task: TaskRecord,
        workspace_dir: Path,
        worktree_dir: Path | None = None,
        contracts: dict[str, Any] | None = None,
    ) -> G3VerificationResult:
        """Enforce cross-family diversity, run ACP test writer, validate & commit tests."""
        feature = task.feature or task.domain
        peer_fam = (self._peer_implementer_family or "").strip().lower()
        my_fam = self._server.family.strip().lower()
        if peer_fam and my_fam != "multi" and my_fam == peer_fam:
            return G3VerificationResult(
                task_id=task.id,
                feature=feature,
                status="escalated_orchestrator",
                summary=(
                    f"Cross-family violation: ACP verifier '{self._server.id}' "
                    f"({self._server.family}) shares family with implementer "
                    f"({self._peer_implementer_family})."
                ),
            )

        if await asyncio.to_thread((workspace_dir / ".git").exists):
            return G3VerificationResult(
                task_id=task.id,
                feature=feature,
                status="infra_failed",
                summary=(
                    "Refusing to run ACP verifier: '.git' must not exist inside sandbox workspace."
                ),
            )

        prompt_text = _build_verifier_prompt(task, self._allowed_test_paths, contracts or {})
        client = StdioACPClient(self._command, cwd=workspace_dir)

        async def _on_update(upd: ACPSessionUpdate) -> None:
            await self._repo.emit_event(
                run_id=task.run_id,
                event_type="acp.update",
                subject_id=task.id,
                payload={
                    "task_id": task.id,
                    "agent_id": self._server.id,
                    "role": "test_writer",
                    "family": self._server.family,
                    "kind": upd.kind,
                    "text": _truncate(upd.text),
                    "tool_name": upd.tool_name,
                    "tool_status": upd.tool_status,
                },
            )
            await self._relay.flush_once()

        async def _on_permission(req: ACPPermissionRequest) -> ACPPermissionDecision:
            decision = evaluate_acp_permission(
                req,
                workspace_dir=workspace_dir,
                write_set=self._allowed_test_paths,
                package_policy=self._package_policy,
                allow_infra=False,
            )
            if not decision.allowed:
                await self._repo.emit_event(
                    run_id=task.run_id,
                    event_type="acp.permission_denied",
                    subject_id=task.id,
                    payload={
                        "task_id": task.id,
                        "agent_id": self._server.id,
                        "role": "test_writer",
                        "tool_name": req.tool_name,
                        "paths": list(req.paths),
                        "reason": decision.reason,
                    },
                )
                await self._relay.flush_once()
            return decision

        try:
            await client.start()
            await client.initialize(timeout_s=min(30.0, self._timeout_s))
            session_id = await client.new_session(
                workspace_dir,
                timeout_s=min(30.0, self._timeout_s),
            )
            await client.prompt(
                session_id,
                prompt_text,
                on_update=_on_update,
                on_permission=_on_permission,
                timeout_s=self._timeout_s,
            )
        except ACPError as exc:
            return G3VerificationResult(
                task_id=task.id,
                feature=feature,
                status="infra_failed",
                summary=str(exc),
            )
        finally:
            await client.aclose()

        changed_files: list[str] = []
        try:
            await asyncio.to_thread(
                validate_workspace_tree,
                workspace_dir,
                ignore_git_dir=False,
            )
            if worktree_dir is not None:
                changed_files = await asyncio.to_thread(
                    sync_workspace_to_worktree,
                    workspace_dir,
                    worktree_dir,
                    self._allowed_test_paths,
                    allow_infra=False,
                )
        except WorkspaceViolationError as exc:
            return G3VerificationResult(
                task_id=task.id,
                feature=feature,
                status="escalated_orchestrator",
                summary=f"ACP verifier violated write boundary: {exc}",
            )

        if self._test_runner is not None:
            passed, detail = await self._test_runner(
                worktree_dir or workspace_dir,
                changed_files,
            )
            if not passed:
                return G3VerificationResult(
                    task_id=task.id,
                    feature=feature,
                    status="code_wrong",
                    test_files=changed_files,
                    summary=detail,
                )

        committed_sha: str | None = None
        if worktree_dir is not None and self._git is not None and changed_files:
            try:
                status_paths = await self._git.status_paths(worktree_dir)
                if status_paths:
                    committed_sha = await self._git.commit(
                        worktree_dir,
                        f"test(g3:{feature}): add black-box tests via {self._server.id}",
                        self._allowed_test_paths,
                        allow_infra=False,
                    )
            except (GitError, WorkspaceViolationError) as exc:
                return G3VerificationResult(
                    task_id=task.id,
                    feature=feature,
                    status="infra_failed",
                    test_files=changed_files,
                    summary=str(exc),
                )

        return G3VerificationResult(
            task_id=task.id,
            feature=feature,
            status="verified",
            committed_test_sha=committed_sha,
            test_files=changed_files,
            summary=f"ACP verifier '{self._server.id}' ({self._server.family}) verified G3.",
        )
