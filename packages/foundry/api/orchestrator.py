"""Live background RunSupervisor orchestration wired to per-user BYOK vaults & sandboxes."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import shutil
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from langgraph.checkpoint.memory import MemorySaver

from foundry.agents.graphs.implementer_graph import (
    ImplementerGraphDeps,
    build_implementer_graph,
    implementer_thread_id,
)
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
from foundry.sandbox.protocol import SandboxProvider
from foundry.sandbox.semaphore import HeavyExecSemaphore
from foundry.sandbox.workspace_sync import sync_worktree_to_workspace
from foundry.security.hardened_git import HardenedGit
from foundry.security.vault import SecretReader, VaultError
from foundry.stack_packs import FastAPIReactPostgresPack, StackPack
from foundry.supervisor import (
    ParallelWaveScheduler,
    RunStateSummary,
    RunSupervisor,
    create_postgres_saver_context,
)
from foundry.verification.gates import GateRunner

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
        root = self._run_roots.pop(run_id, None)
        if root is not None and root.exists():
            with contextlib.suppress(OSError):
                shutil.rmtree(root)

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
        sandbox_provider: SandboxProvider,
        gateway: ModelGateway,
        budget_cfg: Any,
    ) -> ParallelWaveScheduler:
        run_root = self._run_roots.get(run.id)
        if run_root is None:
            run_root = Path(tempfile.mkdtemp(prefix=f"foundry-run-{run.id}-"))
            self._run_roots[run.id] = run_root

        repo_dir = run_root / "repo"
        worktrees_root = run_root / "worktrees"
        workspaces_root = run_root / "workspaces"
        worktrees_root.mkdir(parents=True, exist_ok=True)
        workspaces_root.mkdir(parents=True, exist_ok=True)
        self._run_workspaces[run.id] = repo_dir

        git = HardenedGit()
        if not (repo_dir / ".git").exists():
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

        global_cfg = default_foundry_config()
        semaphore = HeavyExecSemaphore(global_cfg.runtime.max_heavy_exec_slots)
        reservations = WriteReservationManager(self._state.repo)
        package_policy = self._stack_pack.curated_package_policy()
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
            await git.create_worktree(repo_dir, branch_name, "main", worktree_dir)
            await asyncio.to_thread(sync_worktree_to_workspace, worktree_dir, workspace_dir)

            allow_infra = task.domain == "infra" or any(p.startswith(".github/") for p in write_set)
            sbx = await sandbox_provider.create(
                task.id,
                self._stack_pack.sandbox_image,
                workspace_dir,
                {},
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
                    run_frontend=task.domain in {"frontend", "integration"},
                    run_schemathesis=task.domain in {"backend", "integration"},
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
                    task=task,
                    write_set=write_set,
                    contracts=dict(context.get("contracts") or {}),
                )
                graph = build_implementer_graph(deps, checkpointer=MemorySaver())
                tid = implementer_thread_id(run.id, task.id, task.attempt + 1)
                init_state = {
                    "run_id": run.id,
                    "task_id": task.id,
                    "task_slug": task.feature or task.domain,
                    "attempt": task.attempt + 1,
                    "max_attempts": max(1, task.max_attempts),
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

        return ParallelWaveScheduler(
            self._state.repo,
            reservations,
            merge_queue,
            self._state.relay,
            worker_fn=_worker_fn,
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
            use_sandbox = exec_mode == "sandbox" or (
                exec_mode == "auto"
                and self._state.sandbox_provider is not None
                and self._cassettes is None
            )
            scheduler: ParallelWaveScheduler | None = None
            if use_sandbox and self._state.sandbox_provider is not None:
                scheduler = await self._build_sandbox_scheduler(
                    run=run_rec,
                    sandbox_provider=self._state.sandbox_provider,
                    gateway=gateway,
                    budget_cfg=proj_cfg.budgets,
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
