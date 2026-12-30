"""Live background RunSupervisor orchestration wired to per-user BYOK vaults & sandboxes."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import shutil
import tempfile
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from langgraph.checkpoint.memory import MemorySaver

from foundry.acp import ACPImplementerWorker, ACPVerifierWorker, get_acp_server
from foundry.agents.graphs.implementer_graph import (
    ImplementerGraphDeps,
    build_implementer_graph,
    implementer_thread_id,
)
from foundry.agents.graphs.verifier_graph import (
    G3VerificationResult,
    VerifierGraphDeps,
    run_g3_verification,
)
from foundry.api.workspace_export import build_workspace_snapshot_payload
from foundry.blackboard.events import EventRelay
from foundry.blackboard.models import RunRecord, TaskRecord
from foundry.blackboard.repository import NotFoundError
from foundry.concurrency.merge_queue import SerialMergeQueue
from foundry.concurrency.reservations import WriteReservationManager
from foundry.config.catalog import get_provider_catalog_entry, provider_config_from_catalog
from foundry.config.loader import default_foundry_config, ensure_subscription_provider
from foundry.config.schemas import (
    AgentRosterConfig,
    ApiKeyEntry,
    ApiKeysRegistryConfig,
    ModelProfile,
    ModelsConfig,
    ProviderConfig,
    TokenPrice,
    TransportKind,
)
from foundry.gateway.cassette import CassetteStore
from foundry.gateway.protocol import TransportError
from foundry.gateway.router import GatewayPolicyError, ModelGateway, RunBudgetState
from foundry.mcp_servers.git_server import GitMCPServer
from foundry.mcp_servers.sandbox_server import SandboxMCPServer
from foundry.sandbox.factory import sandbox_db_env
from foundry.sandbox.protocol import SandboxProvider
from foundry.sandbox.repo_inspector import BROWNFIELD_IGNORED_DIRS
from foundry.sandbox.semaphore import HeavyExecSemaphore
from foundry.sandbox.workspace_sync import sync_worktree_to_workspace
from foundry.security.hardened_git import GitError, HardenedGit
from foundry.security.vault import SecretReader, VaultError
from foundry.stack_packs import FastAPIReactPostgresPack, StackPack
from foundry.supervisor import (
    ParallelWaveScheduler,
    RunStateSummary,
    RunSupervisor,
    create_postgres_saver_context,
)
from foundry.verification.gates import GateRunner
from foundry.verification.models import G4ReviewResult, GateReport
from foundry.verification.review import G4Reviewer

if TYPE_CHECKING:
    from foundry.api.state import DaemonState

ExecutionMode = Literal["auto", "plan_only", "sandbox"]


def _provider_for_key(entry: ApiKeyEntry) -> ProviderConfig:
    cat = get_provider_catalog_entry(entry.provider)
    if cat is not None:
        return provider_config_from_catalog(cat, key_ref=entry.key_ref)
    return ProviderConfig(
        transport=TransportKind.OPENAI_COMPAT,
        base_url="https://api.openai.com/v1",
        key_ref=entry.key_ref,
        family=entry.provider or "custom",
    )


def apply_roster_to_models(
    models_cfg: ModelsConfig,
    roster: AgentRosterConfig,
    registry: ApiKeysRegistryConfig,
    *,
    cloud_mode: bool = False,
) -> ModelsConfig:
    """Project the user's 3-layer agent roster and named API keys onto `ModelsConfig`."""
    base_cfg = ensure_subscription_provider(models_cfg)
    providers = dict(base_cfg.providers)
    profiles = dict(base_cfg.profiles)
    roles = dict(base_cfg.assignments.roles)
    policies = base_cfg.policies
    if cloud_mode and policies.allow_openai_subscription_cli:
        policies = policies.model_copy(update={"allow_openai_subscription_cli": False})

    keys_by_name = {k.name: k for k in registry.keys}
    enabled_slots = sorted(
        (slot for slot in roster.agents if slot.enabled),
        key=lambda s: int(s.layer),
    )

    for slot in enabled_slots:
        role_key = str(slot.role)
        slot_profile_name = f"@slot_{role_key}"
        if slot.auth_source == "api_key" and slot.api_key_var:
            entry = keys_by_name.get(slot.api_key_var)
            if entry is None:
                continue
            provider_key = f"key_{entry.name.lower()}"
            providers[provider_key] = _provider_for_key(entry)
            cat = get_provider_catalog_entry(entry.provider)
            fallback_model = cat.models[0] if cat and cat.models else "gpt-4.1-mini"
            chosen_model = (slot.model_name or fallback_model).strip()
            profiles[slot_profile_name] = ModelProfile(
                provider=provider_key,
                model=chosen_model,
                family=providers[provider_key].family,
                price=TokenPrice(**{"in": 0.0, "out": 0.0}),
                fallbacks=[],
            )
            roles[role_key] = slot_profile_name
        elif slot.auth_source == "openai_subscription":
            if cloud_mode:
                # Never route Cloud Web runs to local CLI binaries (A7-2)
                continue
            chosen_model = (slot.model_name or "gpt-5").strip()
            profiles[slot_profile_name] = ModelProfile(
                provider="openai_subscription_cli",
                model=chosen_model,
                family="openai",
                price=TokenPrice(**{"in": 0.0, "out": 0.0}),
                fallbacks=[],
            )
            roles[role_key] = slot_profile_name
        elif slot.model_profile in profiles:
            roles[role_key] = slot.model_profile

    assignments = base_cfg.assignments.model_copy(update={"roles": roles})
    return ModelsConfig(
        providers=providers,
        profiles=profiles,
        assignments=assignments,
        policies=policies,
    )


@asynccontextmanager
async def _noop_checkpointer_ctx(saver: MemorySaver) -> AsyncIterator[MemorySaver]:
    yield saver


def _resolve_implementer_family(models_cfg: ModelsConfig) -> str | None:
    prof_name = models_cfg.assignments.roles.get("implementer")
    if prof_name and prof_name in models_cfg.profiles:
        prof = models_cfg.profiles[prof_name]
        if prof.family:
            return prof.family
        prov = models_cfg.providers.get(prof.provider)
        return prov.family if prov else None
    return None


class _SandboxG5Verifier:
    """Runs Gate G5 combined-code checks inside a fresh sandbox without re-acquiring semaphore."""

    def __init__(
        self,
        *,
        run_id: str,
        sandbox_provider: SandboxProvider,
        stack_pack: StackPack,
        git: HardenedGit,
        repo: Any,
        relay: EventRelay,
        pinned_openapi: dict[str, Any] | None = None,
        pinned_testids: Sequence[str] = (),
    ) -> None:
        self._run_id = run_id
        self._sandbox_provider = sandbox_provider
        self._stack_pack = stack_pack
        self._git = git
        self._repo = repo
        self._relay = relay
        self._pinned_openapi = pinned_openapi
        self._pinned_testids = list(pinned_testids)

    async def verify_combined(
        self,
        *,
        worktree_dir: Path,
        workspace_dir: Path,
        task: TaskRecord,
        base_sha: str,
        allowed_write_set: Sequence[str],
    ) -> GateReport:
        sbx = await self._sandbox_provider.create(
            f"g5_{task.id}",
            self._stack_pack.sandbox_image,
            workspace_dir,
            sandbox_db_env(),
        )
        try:
            # SerialMergeQueue already holds HeavyExecSemaphore(MERGE_QUEUE_G5),
            # so pass semaphore=None to prevent nested semaphore deadlock.
            runner = GateRunner(
                self._sandbox_provider,
                sbx,
                stack_pack=self._stack_pack,
                git=self._git,
                worktree_dir=worktree_dir,
                write_set=allowed_write_set,
                pinned_openapi=self._pinned_openapi,
                pinned_testids=self._pinned_testids,
                run_frontend=task.domain in {"frontend", "integration"},
                run_schemathesis=task.domain in {"backend", "integration"},
                allow_infra=task.domain == "infra",
                semaphore=None,
            )
            report = await runner.run_g5(
                base_sha=base_sha,
                extra_allowed_paths=allowed_write_set,
            )
            await self._repo.emit_event(
                run_id=self._run_id,
                event_type="gate.g5_completed",
                subject_id=task.id,
                payload={
                    "task_id": task.id,
                    "passed": report.passed,
                    "checks": [{"name": c.name, "passed": c.passed} for c in report.checks],
                    "violations": len(report.violations),
                    "summary": report.summary(),
                },
            )
            await self._relay.flush_once()
            return report
        finally:
            with contextlib.suppress(Exception):
                await self._sandbox_provider.destroy(sbx)


class RunOrchestrationService:
    """Runs background Wave 1 -> Wave 2 `RunSupervisor` workflows per Blackboard run."""

    def __init__(
        self,
        state: DaemonState,
        *,
        cassettes: CassetteStore | None = None,
        max_concurrent_runs: int = 4,
        gateway_factory: Callable[..., ModelGateway] | None = None,
        stack_pack: StackPack | None = None,
    ) -> None:
        self._state = state
        self._cassettes = cassettes
        self._max_concurrent_runs = max(1, max_concurrent_runs)
        self._gateway_factory = gateway_factory
        self._stack_pack = stack_pack or FastAPIReactPostgresPack()
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._run_contexts: dict[str, dict[str, Any]] = {}
        self._run_roots: dict[str, Path] = {}
        self._run_workspaces: dict[str, Path] = {}
        self._run_base_shas: dict[str, str] = {}
        self._task_worktrees: dict[str, dict[str, Path]] = {}
        self._memory_checkpointer = MemorySaver()

    def is_running(self, run_id: str) -> bool:
        task = self._active_tasks.get(run_id)
        return task is not None and not task.done()

    def get_run_workspace(self, run_id: str) -> Path | None:
        ws = self._run_workspaces.get(run_id)
        if ws is not None and ws.is_dir():
            return ws
        return None

    async def launch_run(
        self,
        run_id: str,
        user_id: str,
        *,
        spec: str,
        app_name: str,
        task_slug: str | None = None,
        execution_mode: ExecutionMode = "auto",
        repo_mode: Literal["greenfield", "existing_repo"] = "greenfield",
        repo_path: str | None = None,
        pinned_openapi: dict[str, Any] | None = None,
        pinned_openapi_yaml: str | None = None,
        pinned_testids: list[str] | tuple[str, ...] = (),
        pinned_testids_yaml: str | None = None,
    ) -> bool:
        """Start background orchestration for `run_id` (returns False if already running)."""
        if self.is_running(run_id):
            return False
        running_count = sum(1 for t in self._active_tasks.values() if not t.done())
        if running_count >= self._max_concurrent_runs:
            raise RuntimeError(
                f"Maximum concurrent orchestrated runs ({self._max_concurrent_runs}) reached."
            )

        self._run_contexts[run_id] = {
            "user_id": user_id,
            "spec": spec,
            "app_name": app_name,
            "task_slug": task_slug or app_name,
            "execution_mode": execution_mode,
            "repo_mode": repo_mode,
            "repo_path": repo_path,
            "pinned_openapi": pinned_openapi,
            "pinned_openapi_yaml": pinned_openapi_yaml,
            "pinned_testids": list(pinned_testids),
            "pinned_testids_yaml": pinned_testids_yaml,
        }
        task = asyncio.create_task(
            self._execute_lifecycle(run_id, mode="start"),
            name=f"foundry-orchestrator:{run_id}",
        )
        self._active_tasks[run_id] = task
        task.add_done_callback(functools.partial(self._on_task_done, run_id))
        return True

    async def resume_run(self, run_id: str, user_id: str) -> bool:
        """Resume a paused or decision-unblocked background orchestration task."""
        if self.is_running(run_id):
            return False
        if run_id not in self._run_contexts:
            run = await self._state.repo.get_run(run_id)
            msgs = await self._state.repo.list_messages(f"chat_{run_id}")
            first_human = next((m.body for m in msgs if m.from_id == "human"), "")
            self._run_contexts[run_id] = {
                "user_id": user_id,
                "spec": first_human or f"Build {run.project_id}",
                "app_name": run.project_id,
                "task_slug": run.project_id,
                "execution_mode": "auto",
                "pinned_openapi": None,
                "pinned_openapi_yaml": None,
                "pinned_testids": [],
                "pinned_testids_yaml": None,
            }
        else:
            self._run_contexts[run_id]["user_id"] = user_id

        running_count = sum(1 for t in self._active_tasks.values() if not t.done())
        if running_count >= self._max_concurrent_runs:
            return False

        task = asyncio.create_task(
            self._execute_lifecycle(run_id, mode="resume"),
            name=f"foundry-orchestrator:{run_id}",
        )
        self._active_tasks[run_id] = task
        task.add_done_callback(functools.partial(self._on_task_done, run_id))
        return True

    async def cancel_run(self, run_id: str) -> bool:
        """Cancel any active orchestration task for `run_id` and clean its workspace."""
        task = self._active_tasks.pop(run_id, None)
        cancelled = False
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            cancelled = True
        self._cleanup_run_dir(run_id)
        return cancelled

    async def shutdown(self) -> None:
        """Cancel all active background runs cleanly during FastAPI lifespan teardown."""
        for run_id in list(self._active_tasks):
            await self.cancel_run(run_id)
        for run_id in list(self._run_roots):
            self._cleanup_run_dir(run_id)

    def _on_task_done(self, run_id: str, task: asyncio.Task[None]) -> None:
        if self._active_tasks.get(run_id) is task:
            self._active_tasks.pop(run_id, None)
        if not task.cancelled():
            with contextlib.suppress(Exception):
                _ = task.exception()

    def _cleanup_run_dir(self, run_id: str) -> None:
        self._run_workspaces.pop(run_id, None)
        self._run_base_shas.pop(run_id, None)
        self._task_worktrees.pop(run_id, None)
        root = self._run_roots.pop(run_id, None)
        if root is not None and root.exists():
            with contextlib.suppress(OSError):
                shutil.rmtree(root)

    async def _persist_workspace_snapshot(
        self,
        run_id: str,
        repo_dir: Path,
        *,
        git: HardenedGit | None = None,
    ) -> None:
        if not await asyncio.to_thread(repo_dir.is_dir):
            return
        try:
            await self._state.repo.get_run(run_id)
        except NotFoundError:
            return
        base_sha = self._run_base_shas.get(run_id)
        archive_gzip, manifest, diff_summary, head_sha = await build_workspace_snapshot_payload(
            repo_dir,
            base_sha=base_sha,
            git=git,
        )
        await self._state.repo.save_workspace_snapshot(
            run_id=run_id,
            archive_gzip=archive_gzip,
            manifest=manifest,
            diff_summary=diff_summary,
            base_sha=base_sha,
            head_sha=head_sha,
        )
        await self._state.repo.emit_event(
            run_id=run_id,
            event_type="workspace.snapshot_saved",
            subject_id=run_id,
            payload={
                "run_id": run_id,
                "file_count": len(manifest),
                "archive_bytes": len(archive_gzip),
                "head_sha": head_sha,
            },
        )
        await self._state.relay.flush_once()

    async def _post_chat_update(self, run_id: str, body: str) -> None:
        thread_id = f"chat_{run_id}"
        try:
            await self._state.repo.get_run(run_id)
        except NotFoundError:
            return
        msg = await self._state.repo.post_message(
            thread_id=thread_id,
            from_id="orchestrator",
            to_id="human",
            body=body,
        )
        await self._state.repo.emit_event(
            run_id=run_id,
            event_type="chat.message_posted",
            subject_id=msg.id,
            payload={
                "thread_id": thread_id,
                "message_id": msg.id,
                "from_id": "orchestrator",
                "body": msg.body,
            },
        )
        await self._state.relay.flush_once()

    def _make_gateway(
        self,
        models_cfg: ModelsConfig,
        *,
        secret_reader: SecretReader,
        proj_cfg: Any,
    ) -> ModelGateway:
        if self._gateway_factory is not None:
            return self._gateway_factory(
                models_cfg,
                vault=secret_reader,
                data_policy=proj_cfg.data_policy,
                cassettes=self._cassettes,
                run_budget=RunBudgetState(proj_cfg.budgets),
            )
        return ModelGateway(
            models_cfg,
            vault=secret_reader,
            data_policy=proj_cfg.data_policy,
            cassettes=self._cassettes,
            run_budget=RunBudgetState(proj_cfg.budgets),
        )

    async def _build_sandbox_scheduler(
        self,
        *,
        run: RunRecord,
        sandbox_provider: SandboxProvider | None,
        gateway: ModelGateway,
        models_cfg: ModelsConfig,
        budget_cfg: Any,
        roster: AgentRosterConfig | None = None,
        repo_mode: Literal["greenfield", "existing_repo"] = "greenfield",
        repo_path: str | None = None,
        pinned_openapi: dict[str, Any] | None = None,
        pinned_testids: Sequence[str] = (),
    ) -> ParallelWaveScheduler:
        run_root = self._run_roots.get(run.id)
        if run_root is None:
            run_root = Path(tempfile.mkdtemp(prefix=f"foundry-run-{run.id}-"))
            self._run_roots[run.id] = run_root

        repo_dir = run_root / "repo"
        worktrees_root = run_root / "worktrees"
        workspaces_root = run_root / "workspaces"
        await asyncio.to_thread(worktrees_root.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(workspaces_root.mkdir, parents=True, exist_ok=True)
        self._run_workspaces[run.id] = repo_dir

        is_brownfield = repo_mode == "existing_repo" and bool(repo_path)
        target_branch = f"foundry/{run.id}" if is_brownfield else "main"

        git = HardenedGit()
        if not await asyncio.to_thread((repo_dir / ".git").exists):
            if is_brownfield and repo_path is not None:
                base_sha = await git.clone_local(
                    Path(repo_path),
                    repo_dir,
                    branch_name=target_branch,
                    ignored_dirs=BROWNFIELD_IGNORED_DIRS,
                )
                self._run_base_shas[run.id] = base_sha
            else:
                await git.init_repo(repo_dir)
                self._stack_pack.scaffold(repo_dir, app_name=run.project_id or "foundry-app")
                await git.commit(
                    repo_dir,
                    f"chore(wave0): scaffold {run.project_id}",
                    [
                        "backend/",
                        "frontend/",
                        "contracts/",
                        "infra/",
                        "e2e/",
                        ".spectral.yaml",
                        ".github/workflows/",
                    ],
                    allow_infra=True,
                )
                self._run_base_shas[run.id] = await git.head_sha(repo_dir, target_branch)
            await self._persist_workspace_snapshot(run.id, repo_dir, git=git)
        elif run.id not in self._run_base_shas:
            self._run_base_shas[run.id] = await git.head_sha(repo_dir, target_branch)

        global_cfg = default_foundry_config()
        semaphore = HeavyExecSemaphore(global_cfg.runtime.max_heavy_exec_slots)
        reservations = WriteReservationManager(self._state.repo)
        package_policy = self._stack_pack.curated_package_policy()

        acp_impl_cfg = None
        acp_verif_cfg = None
        if self._state.storage_mode != "db" and roster is not None:
            acp_impl_slot = next(
                (
                    s
                    for s in roster.agents
                    if s.enabled
                    and s.layer == 3
                    and s.role == "implementer"
                    and s.auth_source == "acp_agent"
                    and s.acp_agent_id
                ),
                None,
            )
            acp_verif_slot = next(
                (
                    s
                    for s in roster.agents
                    if s.enabled
                    and s.layer == 3
                    and s.role == "test_writer"
                    and s.auth_source == "acp_agent"
                    and s.acp_agent_id
                ),
                None,
            )
            if acp_impl_slot and acp_impl_slot.acp_agent_id:
                acp_impl_cfg = get_acp_server(acp_impl_slot.acp_agent_id)
            if acp_verif_slot and acp_verif_slot.acp_agent_id:
                acp_verif_cfg = get_acp_server(acp_verif_slot.acp_agent_id)

        impl_family = (
            acp_impl_cfg.family
            if acp_impl_cfg is not None
            else _resolve_implementer_family(models_cfg)
        )
        g5_verifier = (
            _SandboxG5Verifier(
                run_id=run.id,
                sandbox_provider=sandbox_provider,
                stack_pack=self._stack_pack,
                git=git,
                repo=self._state.repo,
                relay=self._state.relay,
                pinned_openapi=pinned_openapi,
                pinned_testids=pinned_testids,
            )
            if sandbox_provider is not None
            else None
        )

        async def _on_task_merged(_merged_task: TaskRecord, _sha: str) -> None:
            await self._persist_workspace_snapshot(run.id, repo_dir, git=git)

        merge_queue = SerialMergeQueue(
            self._state.repo,
            git,
            semaphore,
            reservations,
            repo_dir=repo_dir,
            worktrees_root=worktrees_root,
            workspaces_root=workspaces_root,
            package_policy=package_policy,
            budget_cfg=budget_cfg,
            g5_verifier=g5_verifier,
            on_merged=_on_task_merged,
            target_branch=target_branch,
        )

        async def _worker_fn(task: TaskRecord, context: dict[str, Any]) -> dict[str, Any]:
            write_set = list(context.get("write_set") or []) or self._stack_pack.default_write_set(
                task.domain, task.feature, task.kind
            )
            slug = f"{task.id}-a{task.attempt + 1}"
            worktree_dir = worktrees_root / slug
            workspace_dir = workspaces_root / slug
            branch_name = task.branch or f"task/{slug}"
            if await asyncio.to_thread(worktree_dir.exists):
                await git.remove_worktree(repo_dir, worktree_dir)
            await git.create_worktree(repo_dir, branch_name, target_branch, worktree_dir)
            self._task_worktrees.setdefault(run.id, {})[task.id] = worktree_dir
            fresh_task = await self._state.repo.update_task_metadata(
                task.id,
                task.version,
                branch=branch_name,
                worktree_path=str(worktree_dir),
            )
            await asyncio.to_thread(sync_worktree_to_workspace, worktree_dir, workspace_dir)

            allow_infra = task.domain == "infra" or any(p.startswith(".github/") for p in write_set)

            if acp_impl_cfg is not None:
                sbx = None
                gate_runner: GateRunner | None = None
                try:
                    if sandbox_provider is not None:
                        sbx = await sandbox_provider.create(
                            task.id,
                            self._stack_pack.sandbox_image,
                            workspace_dir,
                            sandbox_db_env(),
                        )
                        gate_runner = GateRunner(
                            sandbox_provider,
                            sbx,
                            stack_pack=self._stack_pack,
                            git=git,
                            worktree_dir=worktree_dir,
                            write_set=write_set,
                            pinned_openapi=pinned_openapi,
                            pinned_testids=pinned_testids,
                            run_frontend=fresh_task.domain in {"frontend", "integration"},
                            run_schemathesis=fresh_task.domain in {"backend", "integration"},
                            allow_infra=allow_infra,
                            semaphore=semaphore,
                        )
                    acp_worker = ACPImplementerWorker(
                        acp_impl_cfg,
                        repo=self._state.repo,
                        relay=self._state.relay,
                        git=git,
                        write_set=write_set,
                        package_policy=package_policy,
                        gate_runner=gate_runner,
                        allow_infra=allow_infra,
                    )
                    return await acp_worker.run_task(
                        task=fresh_task,
                        workspace_dir=workspace_dir,
                        worktree_dir=worktree_dir,
                        contracts=dict(context.get("contracts") or {}),
                    )
                finally:
                    if sbx is not None and sandbox_provider is not None:
                        with contextlib.suppress(Exception):
                            await sandbox_provider.destroy(sbx)

            if sandbox_provider is None:
                return {
                    "status": "failed",
                    "committed_sha": None,
                    "error": "No sandbox provider or local ACP implementer configured.",
                }

            sbx = await sandbox_provider.create(
                task.id,
                self._stack_pack.sandbox_image,
                workspace_dir,
                sandbox_db_env(),
            )
            try:
                sandbox_mcp = SandboxMCPServer(
                    sandbox_provider,
                    sbx,
                    write_set=write_set,
                    package_policy=package_policy,
                    allow_infra=allow_infra,
                )
                git_mcp = GitMCPServer(
                    git,
                    worktree_dir=worktree_dir,
                    workspace_dir=workspace_dir,
                    write_set=write_set,
                    allow_infra=allow_infra,
                )
                gate_runner = GateRunner(
                    sandbox_provider,
                    sbx,
                    stack_pack=self._stack_pack,
                    git=git,
                    worktree_dir=worktree_dir,
                    write_set=write_set,
                    pinned_openapi=pinned_openapi,
                    pinned_testids=pinned_testids,
                    run_frontend=fresh_task.domain in {"frontend", "integration"},
                    run_schemathesis=fresh_task.domain in {"backend", "integration"},
                    allow_infra=allow_infra,
                    semaphore=semaphore,
                )
                deps = ImplementerGraphDeps(
                    gateway=gateway,
                    sandbox_mcp=sandbox_mcp,
                    git_mcp=git_mcp,
                    gate_runner=gate_runner,
                    workspace_dir=workspace_dir,
                    worktree_dir=worktree_dir,
                    git=git,
                    repo=self._state.repo,
                    task=fresh_task,
                    write_set=write_set,
                    contracts=dict(context.get("contracts") or {}),
                )
                graph = build_implementer_graph(deps, checkpointer=MemorySaver())
                tid = implementer_thread_id(run.id, fresh_task.id, fresh_task.attempt + 1)
                init_state = {
                    "run_id": run.id,
                    "task_id": fresh_task.id,
                    "task_slug": fresh_task.feature or fresh_task.domain,
                    "attempt": fresh_task.attempt + 1,
                    "max_attempts": max(1, fresh_task.max_attempts),
                    "step_index": 0,
                    "max_steps": int(budget_cfg.agent_step_limit),
                    "final_status": "running",
                }
                out = await graph.ainvoke(init_state, {"configurable": {"thread_id": tid}})
                return {
                    "status": str(out.get("final_status") or "failed"),
                    "committed_sha": out.get("committed_sha"),
                    "new_base_sha": out.get("new_base_sha"),
                    "error": out.get("error"),
                }
            finally:
                with contextlib.suppress(Exception):
                    await sandbox_provider.destroy(sbx)

        async def _g3_verifier(
            task: TaskRecord,
            verify_ctx: dict[str, Any],
        ) -> G3VerificationResult:
            feat = task.feature or ""
            if (
                not feat
                or task.kind not in {"build", "integration"}
                or task.domain not in {"backend", "frontend", "integration"}
            ):
                res = G3VerificationResult(
                    task_id=task.id,
                    feature=feat or task.domain,
                    status="verified",
                    summary="G3 skipped for non-feature task.",
                )
                await self._state.repo.emit_event(
                    run_id=run.id,
                    event_type="gate.g3_completed",
                    subject_id=task.id,
                    payload={
                        "task_id": task.id,
                        "feature": res.feature,
                        "status": "skipped",
                        "summary": res.summary,
                    },
                )
                await self._state.relay.flush_once()
                return res

            worktree_dir = (
                Path(task.worktree_path)
                if task.worktree_path
                else self._task_worktrees.get(run.id, {}).get(
                    task.id, worktrees_root / f"{task.id}-a{task.attempt + 1}"
                )
            )
            g3_ws = workspaces_root / f"{task.id}-a{task.attempt + 1}-g3"
            sync_source = worktree_dir if await asyncio.to_thread(worktree_dir.is_dir) else repo_dir
            await asyncio.to_thread(sync_worktree_to_workspace, sync_source, g3_ws)

            allowed_test_paths: list[str] = []
            if task.domain in {"backend", "integration"}:
                allowed_test_paths.append(f"backend/tests/blackbox/{feat}/")
            if task.domain in {"frontend", "integration"}:
                allowed_test_paths.append(f"frontend/src/features/{feat}/__tests__/")

            if acp_verif_cfg is not None:
                try:
                    acp_verifier = ACPVerifierWorker(
                        acp_verif_cfg,
                        repo=self._state.repo,
                        relay=self._state.relay,
                        allowed_test_paths=allowed_test_paths,
                        git=git if await asyncio.to_thread(worktree_dir.is_dir) else None,
                        package_policy=package_policy,
                        peer_implementer_family=impl_family,
                    )
                    g3_res = await acp_verifier.verify_task(
                        task=task,
                        workspace_dir=g3_ws,
                        worktree_dir=(
                            worktree_dir if await asyncio.to_thread(worktree_dir.is_dir) else None
                        ),
                        contracts=dict(verify_ctx.get("contracts") or {}),
                    )
                    await self._state.repo.emit_event(
                        run_id=run.id,
                        event_type="gate.g3_completed",
                        subject_id=task.id,
                        payload={
                            "task_id": task.id,
                            "feature": g3_res.feature,
                            "status": g3_res.status,
                            "test_files": list(g3_res.test_files),
                            "summary": g3_res.summary,
                            "cost_usd": g3_res.cost_usd,
                        },
                    )
                    await self._state.relay.flush_once()
                    return g3_res
                finally:
                    if await asyncio.to_thread(g3_ws.exists):
                        with contextlib.suppress(OSError):
                            await asyncio.to_thread(shutil.rmtree, g3_ws)

            if sandbox_provider is None:
                if await asyncio.to_thread(g3_ws.exists):
                    with contextlib.suppress(OSError):
                        await asyncio.to_thread(shutil.rmtree, g3_ws)
                res = G3VerificationResult(
                    task_id=task.id,
                    feature=feat,
                    status="verified",
                    summary="G3 skipped: no sandbox provider or ACP verifier configured.",
                )
                await self._state.repo.emit_event(
                    run_id=run.id,
                    event_type="gate.g3_completed",
                    subject_id=task.id,
                    payload={
                        "task_id": task.id,
                        "feature": res.feature,
                        "status": "skipped",
                        "summary": res.summary,
                    },
                )
                await self._state.relay.flush_once()
                return res

            domain_kind = cast(Literal["backend", "frontend", "integration"], task.domain)
            task_ws = await self._state.repo.get_task_write_sets(task.id)
            sbx = await sandbox_provider.create(
                f"g3_{task.id}",
                self._stack_pack.sandbox_image,
                g3_ws,
                sandbox_db_env(),
            )
            try:
                wt_exists = await asyncio.to_thread(worktree_dir.is_dir)
                deps = VerifierGraphDeps(
                    gateway=gateway,
                    provider=sandbox_provider,
                    sandbox=sbx,
                    repo=self._state.repo,
                    task=task,
                    allowed_test_paths=allowed_test_paths,
                    contracts=dict(verify_ctx.get("contracts") or {}),
                    worktree_dir=worktree_dir if wt_exists else None,
                    git=git if wt_exists else None,
                    task_write_set=task_ws,
                    peer_implementer_family=impl_family,
                    declared_testids=list(pinned_testids),
                    domain_kind=domain_kind,
                )
                g3_res = await run_g3_verification(
                    deps,
                    round_num=task.attempt + 1,
                    checkpointer=MemorySaver(),
                )
                await self._state.repo.emit_event(
                    run_id=run.id,
                    event_type="gate.g3_completed",
                    subject_id=task.id,
                    payload={
                        "task_id": task.id,
                        "feature": g3_res.feature,
                        "status": g3_res.status,
                        "test_files": list(g3_res.test_files),
                        "summary": g3_res.summary,
                        "cost_usd": g3_res.cost_usd,
                    },
                )
                await self._state.relay.flush_once()
                if (
                    g3_res.status == "escalated_orchestrator"
                    and "cross-family" in g3_res.summary.lower()
                ):
                    await self._post_chat_update(
                        run.id,
                        f"Gate G3 requires a cross-family verifier key for task '{task.title}': "
                        f"{g3_res.summary}",
                    )
                return g3_res
            finally:
                with contextlib.suppress(Exception):
                    await sandbox_provider.destroy(sbx)
                if await asyncio.to_thread(g3_ws.exists):
                    with contextlib.suppress(OSError):
                        await asyncio.to_thread(shutil.rmtree, g3_ws)

        reviewer = G4Reviewer(gateway)

        async def _g4_reviewer(task: TaskRecord, verify_ctx: dict[str, Any]) -> G4ReviewResult:
            worktree_dir = (
                Path(task.worktree_path)
                if task.worktree_path
                else self._task_worktrees.get(run.id, {}).get(
                    task.id, worktrees_root / f"{task.id}-a{task.attempt + 1}"
                )
            )
            changed_files: list[str] = []
            diff_text = ""
            if await asyncio.to_thread(worktree_dir.is_dir):
                with contextlib.suppress(GitError):
                    changed_files = await git.diff_names(worktree_dir, target_branch)
                    diff_text = await git.diff(worktree_dir, target_branch)

            g3_res = verify_ctx.get("g3_result")
            g3_summary = g3_res.summary if isinstance(g3_res, G3VerificationResult) else ""
            g4_res = await reviewer.review_task(
                task_id=task.id,
                task_title=task.title,
                task_description=task.description,
                changed_files=changed_files,
                diff_text=diff_text,
                contracts=dict(verify_ctx.get("contracts") or {}),
                peer_implementer_family=impl_family,
                g3_summary=g3_summary,
            )
            await self._state.repo.emit_event(
                run_id=run.id,
                event_type="gate.g4_completed",
                subject_id=task.id,
                payload={
                    "task_id": task.id,
                    "approved": g4_res.approved,
                    "skipped": g4_res.skipped,
                    "risk_reasons": list(g4_res.risk.reasons),
                    "findings_count": len(g4_res.findings),
                    "summary": g4_res.summary,
                    "model_used": g4_res.model_used,
                },
            )
            await self._state.relay.flush_once()
            return g4_res

        return ParallelWaveScheduler(
            self._state.repo,
            reservations,
            merge_queue,
            self._state.relay,
            worker_fn=_worker_fn,
            g3_verifier=_g3_verifier,
            g4_reviewer=_g4_reviewer,
            max_concurrent_tasks=global_cfg.runtime.max_concurrent_tasks,
        )

    async def _publish_summary(self, run_id: str, summary: RunStateSummary) -> None:
        if summary.status == "waiting_decision":
            titles = "; ".join(d.title for d in summary.pending_decisions)
            body = (
                f"Paused for human sign-off ({len(summary.pending_decisions)} pending): "
                f"{titles}. Approve or reject the decision card below to continue."
            )
            await self._post_chat_update(run_id, body)
            return

        if summary.status == "completed":
            merged = sum(1 for t in summary.tasks if str(t.status) == "MERGED")
            await self._state.repo.emit_event(
                run_id=run_id,
                event_type="run.completed",
                subject_id=run_id,
                payload={
                    "run_id": run_id,
                    "phase": summary.phase,
                    "contracts": len(summary.contracts),
                    "tasks_merged": merged,
                    "tasks_total": len(summary.tasks),
                },
            )
            await self._post_chat_update(
                run_id,
                f"Build complete — locked {len(summary.contracts)} contract(s) and merged "
                f"{merged}/{len(summary.tasks)} Wave 1 & Wave 2 tasks to main.",
            )
            return

        merged = sum(1 for t in summary.tasks if str(t.status) == "MERGED")
        await self._post_chat_update(
            run_id,
            f"Run paused at phase '{summary.phase}' ({merged}/{len(summary.tasks)} tasks merged).",
        )

    async def _execute_lifecycle(
        self,
        run_id: str,
        *,
        mode: Literal["start", "resume"],
    ) -> None:
        ctx = dict(self._run_contexts.get(run_id) or {})
        user_id = str(ctx.get("user_id") or "local")
        store = self._state.resolve_user_store()

        gateway: ModelGateway | None = None
        try:
            run_rec = await self._state.repo.get_run(run_id)
            models_cfg = await store.load_models(user_id)
            proj_cfg = await store.load_project(user_id)
            roster = await store.load_roster(user_id)
            registry = await store.load_keys_registry(user_id)
            secret_reader = await store.build_secret_reader(user_id)

            effective_models = apply_roster_to_models(
                models_cfg,
                roster,
                registry,
                cloud_mode=self._state.storage_mode == "db",
            )
            gateway = self._make_gateway(
                effective_models,
                secret_reader=secret_reader,
                proj_cfg=proj_cfg,
            )

            exec_mode = str(ctx.get("execution_mode") or "auto")
            raw_repo_mode = str(ctx.get("repo_mode") or "greenfield")
            repo_mode_lit: Literal["greenfield", "existing_repo"] = (
                "existing_repo" if raw_repo_mode == "existing_repo" else "greenfield"
            )
            ctx_repo_path = cast(str | None, ctx.get("repo_path"))
            has_local_acp = self._state.storage_mode != "db" and any(
                s.enabled and s.layer == 3 and s.auth_source == "acp_agent" for s in roster.agents
            )
            is_existing_repo = repo_mode_lit == "existing_repo" and bool(ctx_repo_path)
            use_sandbox = exec_mode == "sandbox" or (
                exec_mode == "auto"
                and self._state.sandbox_provider is not None
                and self._cassettes is None
            )
            should_build_scheduler = (use_sandbox and self._state.sandbox_provider is not None) or (
                exec_mode != "plan_only"
                and (has_local_acp or is_existing_repo)
                and self._cassettes is None
            )
            scheduler: ParallelWaveScheduler | None = None
            if should_build_scheduler:
                scheduler = await self._build_sandbox_scheduler(
                    run=run_rec,
                    sandbox_provider=self._state.sandbox_provider,
                    gateway=gateway,
                    models_cfg=effective_models,
                    budget_cfg=proj_cfg.budgets,
                    roster=roster,
                    repo_mode=repo_mode_lit,
                    repo_path=ctx_repo_path,
                    pinned_openapi=ctx.get("pinned_openapi"),
                    pinned_testids=ctx.get("pinned_testids") or (),
                )

            ckpt_cm = (
                create_postgres_saver_context(self._state.checkpoint_dsn)
                if self._state.checkpoint_dsn
                else _noop_checkpointer_ctx(self._memory_checkpointer)
            )
            async with ckpt_cm as checkpointer:
                if self._state.checkpoint_dsn and hasattr(checkpointer, "setup"):
                    await checkpointer.setup()

                supervisor = RunSupervisor(
                    self._state.repo,
                    models_cfg=effective_models,
                    autonomy_cfg=proj_cfg.autonomy,
                    budget_cfg=proj_cfg.budgets,
                    data_policy=proj_cfg.data_policy,
                    deploy_target=proj_cfg.deploy.target,
                    stack_pack=self._stack_pack,
                    gateway=gateway,
                    relay=self._state.relay,
                    cassettes=self._cassettes,
                    checkpointer=checkpointer,
                    parallel_scheduler=scheduler,
                )
                if mode == "start":
                    summary = await supervisor.start_run(
                        spec=str(ctx.get("spec") or ""),
                        app_name=str(ctx.get("app_name") or run_rec.project_id),
                        task_slug=str(ctx.get("task_slug") or run_rec.project_id),
                        pinned_openapi=ctx.get("pinned_openapi"),
                        pinned_openapi_yaml=ctx.get("pinned_openapi_yaml"),
                        pinned_testids=ctx.get("pinned_testids") or (),
                        pinned_testids_yaml=ctx.get("pinned_testids_yaml"),
                        existing_run_id=run_id,
                    )
                else:
                    summary = await supervisor.resume_run(
                        run_id,
                        pinned_openapi=ctx.get("pinned_openapi"),
                        pinned_openapi_yaml=ctx.get("pinned_openapi_yaml"),
                        pinned_testids=ctx.get("pinned_testids") or (),
                        pinned_testids_yaml=ctx.get("pinned_testids_yaml"),
                    )
            live_repo = self.get_run_workspace(run_id)
            if live_repo is not None:
                await self._persist_workspace_snapshot(
                    run_id,
                    live_repo,
                    git=HardenedGit() if (live_repo / ".git").exists() else None,
                )
            await self._publish_summary(run_id, summary)
        except asyncio.CancelledError:
            raise
        except (VaultError, GatewayPolicyError, TransportError, ValueError) as exc:
            with contextlib.suppress(NotFoundError):
                await self._state.repo.update_run_phase(run_id, "paused")
                await self._state.repo.emit_event(
                    run_id=run_id,
                    event_type="run.paused",
                    subject_id=run_id,
                    payload={"run_id": run_id, "phase": "paused", "reason": str(exc)},
                )
            await self._post_chat_update(
                run_id,
                f"Orchestration paused: {exc}. Configure an official API key in API Keys "
                "and click Resume Build to continue.",
            )
        except Exception as exc:
            with contextlib.suppress(NotFoundError):
                await self._state.repo.update_run_phase(run_id, "failed", ended=True)
                await self._state.repo.emit_event(
                    run_id=run_id,
                    event_type="run.failed",
                    subject_id=run_id,
                    payload={"run_id": run_id, "phase": "failed", "error": str(exc)},
                )
            await self._post_chat_update(run_id, f"Orchestration stopped with error: {exc}")
        finally:
            if gateway is not None:
                await gateway.aclose()
