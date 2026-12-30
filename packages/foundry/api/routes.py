"""FastAPI REST endpoints backing the Foundry Daemon API and Dashboard v0.5 (Section 21.2)."""

from __future__ import annotations

import re
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, HTTPException, Query, Request, Response
from ulid import ULID

from foundry.acp import get_acp_server, list_acp_servers, probe_acp_server
from foundry.api.auth import AuthUser
from foundry.api.github_export import (
    GitHubExportError,
    SecretScanBlockedError,
    push_workspace_to_github,
)
from foundry.api.schemas import (
    ACPProbeResponse,
    ACPServersResponse,
    AgentSlotCreateRequest,
    AgentSlotUpdateRequest,
    ApiKeyCreateRequest,
    ApiKeyPublicRecord,
    ApiKeysStatusResponse,
    AuthConfigResponse,
    AutonomyUpdate,
    ChatMessageCreateRequest,
    ChatRunCreatedResponse,
    ChatSessionSummary,
    ContractVersionsResponse,
    CostsSummaryResponse,
    CreateRunRequest,
    DataPolicyUpdate,
    DecisionResolveRequest,
    FeatureMetricsSummary,
    GitHubExportRequest,
    GitHubExportResponse,
    KeyModelsResponse,
    MetricsSummaryResponse,
    ModelAssignmentsUpdate,
    ModelCostBucket,
    ModelProfileUpsertRequest,
    NoteCreateRequest,
    OpenAISubscriptionStatusResponse,
    OpenAISubscriptionUpdateRequest,
    PreviewEnv,
    PreviewSandboxStartRequest,
    PreviewUrlResponse,
    ProjectSummary,
    ProviderCatalogResponse,
    PurgeTestRunsResponse,
    RepoInspectResponse,
    RunAgentCreateRequest,
    RunControlResponse,
    RunDeleteResponse,
    RunStartOrchestrationRequest,
    RuntimeSettingsResponse,
    TaskDetailResponse,
    TestConnectionRequest,
    TestConnectionResponse,
    VaultUnlockRequest,
    WorkspaceDiffResponse,
    WorkspaceFileContentResponse,
    WorkspaceFileDiff,
    WorkspaceFileEntry,
    WorkspaceFilesResponse,
)
from foundry.api.state import DaemonState
from foundry.api.user_store import UserConfigStore, provider_label
from foundry.api.workspace_export import (
    build_zip_from_dir,
    build_zip_from_snapshot,
    collect_files_from_dir,
    collect_files_from_snapshot,
    detect_language,
    hydrate_snapshot_to_dir,
    list_workspace_files_from_dir,
    parse_unified_diff,
    read_workspace_file_from_dir,
    read_workspace_file_from_snapshot,
)
from foundry.blackboard.models import (
    AgentRecord,
    ContractRecord,
    DecisionRecord,
    LlmCallRecord,
    MessageRecord,
    NoteRecord,
    RunRecord,
    TaskRecord,
    WriteReservationRecord,
)
from foundry.blackboard.repository import NotFoundError, StaleWriteError
from foundry.config.catalog import (
    discover_provider_models,
    get_provider_catalog_entry,
    is_model_compatible_with_provider,
    list_provider_catalog,
    provider_config_from_catalog,
)
from foundry.config.loader import (
    default_foundry_config,
    ensure_subscription_provider,
    load_foundry_config,
)
from foundry.config.schemas import (
    AgentRosterConfig,
    AgentSlotConfig,
    ApiKeyEntry,
    AutonomyConfig,
    DataPolicyConfig,
    ModelProfile,
    ModelsConfig,
    ProviderConfig,
    SecretBackendKind,
    TokenPrice,
    TransportKind,
    normalize_api_key_var_name,
)
from foundry.gateway.protocol import GatewayRequest, TransportError
from foundry.gateway.router import GatewayPolicyError, ModelGateway
from foundry.gateway.transports.openai_codex_cli import detect_codex_cli
from foundry.sandbox import (
    ModalSandboxConfig,
    ModalSandboxProvider,
    PreviewCapableSandboxProvider,
    SandboxError,
    detect_sandbox_backend,
    is_modal_configured,
    sync_worktree_to_workspace,
)
from foundry.sandbox.factory import sandbox_db_env
from foundry.sandbox.repo_inspector import inspect_local_repo
from foundry.security.hardened_git import GitError, HardenedGit
from foundry.security.vault import VaultError
from foundry.security.workspace_guard import WorkspaceViolationError, normalize_repo_path
from foundry.stack_packs import get_stack_pack

api_router = APIRouter(prefix="/api", tags=["daemon"])


def _state(request: Request) -> DaemonState:
    return cast(DaemonState, request.app.state.daemon)


def _current_user_id(request: Request) -> str:
    return str(getattr(request.state, "user_id", None) or "local")


def _run_owner_filter(st: DaemonState, user_id: str) -> str | None:
    if st.storage_mode == "db" and user_id != "local":
        return user_id
    return None


async def _require_run_access(
    st: DaemonState,
    run_id: str,
    user_id: str,
) -> RunRecord:
    try:
        run = await st.repo.get_run(run_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if st.storage_mode == "db" and user_id != "local" and run.owner_user_id != user_id:
        raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
    return run


def _derive_chat_title(prompt: str, explicit_title: str | None = None) -> str:
    if explicit_title and explicit_title.strip():
        return explicit_title.strip()[:80]
    first_line = next((line.strip() for line in prompt.splitlines() if line.strip()), "New run")
    return first_line[:56] + ("…" if len(first_line) > 56 else "")


def _provider_label(provider_id: str) -> str:
    return provider_label(provider_id)


def _ensure_key_provider_in_models(
    models_cfg: ModelsConfig,
    entry: ApiKeyEntry,
) -> tuple[ModelsConfig, str]:
    """Ensure `models_cfg.providers` contains a provider entry bound to `entry`'s key_ref."""
    provider_key = f"key_{entry.name.lower()}"
    cat = get_provider_catalog_entry(entry.provider)
    if cat is not None:
        prov_cfg = provider_config_from_catalog(cat, key_ref=entry.key_ref)
    else:
        prov_cfg = ProviderConfig(
            transport=TransportKind.OPENAI_COMPAT,
            base_url="https://api.openai.com/v1",
            key_ref=entry.key_ref,
            family=entry.provider or "custom",
        )
    existing = models_cfg.providers.get(provider_key)
    if existing is not None and existing == prov_cfg:
        return models_cfg, provider_key
    updated_providers = {**models_cfg.providers, provider_key: prov_cfg}
    return models_cfg.model_copy(update={"providers": updated_providers}), provider_key


@api_router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@api_router.get("/auth/config", response_model=AuthConfigResponse)
async def get_auth_config(request: Request) -> AuthConfigResponse:
    st = _state(request)
    return AuthConfigResponse(
        auth_mode=st.auth_mode,
        cloud_mode=st.storage_mode == "db",
    )


@api_router.get("/auth/me", response_model=AuthUser)
async def get_auth_me(request: Request) -> AuthUser:
    st = _state(request)
    auth_user = getattr(request.state, "auth_user", None)
    if isinstance(auth_user, AuthUser):
        return auth_user
    return AuthUser(user_id=_current_user_id(request), auth_mode=st.auth_mode)


@api_router.get("/projects", response_model=list[ProjectSummary])
async def list_projects(request: Request) -> list[ProjectSummary]:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    proj_cfg = await store.load_project(user_id)
    runs = await st.repo.list_runs(owner_user_id=_run_owner_filter(st, user_id))

    grouped: dict[str, list[RunRecord]] = defaultdict(list)
    for run in runs:
        grouped[run.project_id].append(run)

    summaries: list[ProjectSummary] = []
    seen: set[str] = set()
    # Always place workspace project from .foundry/project.yaml first
    if proj_cfg.name in grouped:
        pid_runs = grouped[proj_cfg.name]
        latest = pid_runs[0]
        seen.add(proj_cfg.name)
        summaries.append(
            ProjectSummary(
                id=proj_cfg.name,
                name=proj_cfg.name,
                stack_pack=proj_cfg.stack_pack,
                run_count=len(pid_runs),
                latest_run_id=latest.id,
                latest_phase=latest.phase,
            )
        )
    else:
        seen.add(proj_cfg.name)
        summaries.append(
            ProjectSummary(
                id=proj_cfg.name,
                name=proj_cfg.name,
                stack_pack=proj_cfg.stack_pack,
                run_count=0,
            )
        )

    for pid, pid_runs in sorted(grouped.items()):
        if pid in seen:
            continue
        seen.add(pid)
        latest = pid_runs[0]
        summaries.append(
            ProjectSummary(
                id=pid,
                name=pid,
                stack_pack=proj_cfg.stack_pack,
                run_count=len(pid_runs),
                latest_run_id=latest.id,
                latest_phase=latest.phase,
            )
        )
    return summaries


@api_router.get("/projects/{project_id}", response_model=ProjectSummary)
async def get_project(project_id: str, request: Request) -> ProjectSummary:
    for item in await list_projects(request):
        if item.id == project_id or item.name == project_id:
            return item
    raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")


@api_router.get("/runs", response_model=list[RunRecord])
async def list_runs(
    request: Request,
    project_id: str | None = Query(default=None),
) -> list[RunRecord]:
    st = _state(request)
    user_id = _current_user_id(request)
    return await st.repo.list_runs(
        project_id=project_id,
        owner_user_id=_run_owner_filter(st, user_id),
    )


@api_router.post("/runs", response_model=ChatRunCreatedResponse)
async def create_run_chat(body: CreateRunRequest, request: Request) -> ChatRunCreatedResponse:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    cleaned_prompt = body.prompt.strip()
    if not cleaned_prompt:
        raise HTTPException(status_code=400, detail="Prompt cannot be empty")

    proj_cfg = await store.load_project(user_id)
    if body.autonomy_preset is not None and body.autonomy_preset != proj_cfg.autonomy.preset:
        new_autonomy = proj_cfg.autonomy.model_copy(update={"preset": body.autonomy_preset})
        proj_cfg = proj_cfg.model_copy(update={"autonomy": new_autonomy})
        await store.save_project(user_id, proj_cfg)

    inspected_repo: RepoInspectResponse | None = None
    repo_mode: Literal["greenfield", "existing_repo"] = body.repo_mode
    resolved_repo_path: str | None = None
    if repo_mode == "existing_repo" or body.repo_path:
        if st.storage_mode == "db":
            raise HTTPException(
                status_code=400,
                detail="Existing local repository mode is only available in local Foundry mode.",
            )
        if not body.repo_path or not body.repo_path.strip():
            raise HTTPException(
                status_code=400,
                detail="repo_path is required when repo_mode is 'existing_repo'.",
            )
        try:
            insp = await inspect_local_repo(Path(body.repo_path.strip()))
        except (ValueError, WorkspaceViolationError, GitError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not insp.is_git_repo or insp.head_sha is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Existing repository must be a git repository with at least one commit "
                    "before starting a Foundry run."
                ),
            )
        inspected_repo = RepoInspectResponse(**insp.model_dump())
        repo_mode = "existing_repo"
        resolved_repo_path = insp.path

    default_slug = inspected_repo.name if inspected_repo is not None else proj_cfg.name
    project_slug = (body.project_id or default_slug).strip() or default_slug
    budget_usd = body.budget_usd if body.budget_usd is not None else proj_cfg.budgets.per_run_usd
    title = _derive_chat_title(cleaned_prompt, body.title)

    run = await st.repo.create_run(
        project_id=project_slug,
        budget_usd=budget_usd,
        data_policy=proj_cfg.data_policy.model_dump(mode="json"),
        phase="planning",
        owner_user_id=user_id,
    )

    thread_id = f"chat_{run.id}"
    await st.repo.ensure_thread(
        run_id=run.id,
        kind="human_chat",
        subject_id=title,
        thread_id=thread_id,
    )
    human_msg = await st.repo.post_message(
        thread_id=thread_id,
        from_id="human",
        to_id="orchestrator",
        body=cleaned_prompt,
    )

    roster = await store.load_roster(user_id)
    enabled_slots = sorted(
        (slot for slot in roster.agents if slot.enabled),
        key=lambda s: int(s.layer),
    )
    slot_to_agent_id: dict[str, str] = {}
    registered_agents: list[AgentRecord] = []
    for slot in enabled_slots:
        parent_agent_id = slot_to_agent_id.get(slot.parent_id) if slot.parent_id else None
        agent_rec = await st.repo.register_agent(
            run_id=run.id,
            role=slot.role,
            domain=slot.domain,
            parent_agent_id=parent_agent_id,
            model_profile=slot.model_profile,
            graph_thread_id=f"{run.id}:layer{slot.layer}:{slot.id}",
        )
        slot_to_agent_id[slot.id] = agent_rec.id
        registered_agents.append(agent_rec)

    will_orchestrate = body.auto_start and st.orchestrator is not None
    layer_counts = {layer: sum(1 for s in enabled_slots if s.layer == layer) for layer in (1, 2, 3)}
    bound_keys = sorted({s.api_key_var for s in enabled_slots if s.api_key_var})
    key_summary = f" using bound key variable(s) {', '.join(bound_keys)}" if bound_keys else ""
    next_note = (
        "Starting Wave 1 -> Wave 2 contract-first orchestration now..."
        if will_orchestrate
        else (
            "Orchestration is in planning mode — review agent hierarchy in the Agents tab or "
            "send follow-up instructions below."
        )
    )
    branch_note = (
        f" Cloned from {inspected_repo.current_branch or 'HEAD'} onto isolated branch "
        f"`foundry/{run.id}` (your working tree stays untouched)."
        if inspected_repo is not None
        else ""
    )
    reply_body = (
        f"Initialized run {run.id} for {project_slug} with {len(registered_agents)} active "
        f"agents across 3 layers (L1 orchestrators: {layer_counts[1]}, L2 domain leads: "
        f"{layer_counts[2]}, L3 implementers & verifiers: {layer_counts[3]}){key_summary}."
        f"{branch_note} {next_note}"
    )
    orch_msg = await st.repo.post_message(
        thread_id=thread_id,
        from_id="orchestrator",
        to_id="human",
        body=reply_body,
    )

    await st.repo.emit_event(
        run_id=run.id,
        event_type="run.created",
        subject_id=run.id,
        payload={
            "run_id": run.id,
            "project_id": project_slug,
            "title": title,
            "phase": run.phase,
            "agents_registered": len(registered_agents),
            "orchestration_started": will_orchestrate,
            "repo_mode": repo_mode,
            "integration_branch": f"foundry/{run.id}" if repo_mode == "existing_repo" else "main",
        },
    )
    await st.repo.emit_event(
        run_id=run.id,
        event_type="chat.message_posted",
        subject_id=orch_msg.id,
        payload={"thread_id": thread_id, "message_id": orch_msg.id, "from_id": "orchestrator"},
    )
    await st.relay.flush_once()

    orchestration_started = False
    if will_orchestrate and st.orchestrator is not None:
        try:
            orchestration_started = await st.orchestrator.launch_run(
                run.id,
                user_id,
                spec=cleaned_prompt,
                app_name=project_slug,
                task_slug=project_slug,
                execution_mode=body.execution_mode,
                repo_mode=repo_mode,
                repo_path=resolved_repo_path,
            )
        except RuntimeError as exc:
            await st.repo.post_message(
                thread_id=thread_id,
                from_id="orchestrator",
                to_id="human",
                body=f"Could not auto-start build queue: {exc}",
            )
            await st.relay.flush_once()

    summary = ChatSessionSummary(
        run_id=run.id,
        title=title,
        project_id=run.project_id,
        phase=run.phase,
        message_count=2,
        agent_count=len(registered_agents),
        is_chat_session=True,
        started_at=run.started_at,
        ended_at=run.ended_at,
    )
    return ChatRunCreatedResponse(
        run=run,
        chat=summary,
        messages=[human_msg, orch_msg],
        agents=registered_agents,
        orchestration_started=orchestration_started,
    )


@api_router.get("/chats", response_model=list[ChatSessionSummary])
async def list_chats(request: Request) -> list[ChatSessionSummary]:
    st = _state(request)
    user_id = _current_user_id(request)
    runs = await st.repo.list_runs(owner_user_id=_run_owner_filter(st, user_id))
    summaries: list[ChatSessionSummary] = []
    for run in runs:
        thread = await st.repo.get_thread(f"chat_{run.id}")
        msgs = await st.repo.list_messages(f"chat_{run.id}") if thread is not None else []
        agents = await st.repo.list_agents(run.id)
        is_chat = thread is not None
        subject = thread.get("subject_id") if thread is not None else None
        title = (
            str(subject)
            if isinstance(subject, str) and subject.strip()
            else f"{run.project_id} · {run.phase.replace('_', ' ')}"
        )
        summaries.append(
            ChatSessionSummary(
                run_id=run.id,
                title=title,
                project_id=run.project_id,
                phase=run.phase,
                message_count=len(msgs),
                agent_count=len(agents),
                is_chat_session=is_chat,
                started_at=run.started_at,
                ended_at=run.ended_at,
            )
        )
    return summaries


@api_router.delete("/runs/{run_id}", response_model=RunDeleteResponse)
async def delete_run(run_id: str, request: Request) -> RunDeleteResponse:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    if st.orchestrator is not None:
        await st.orchestrator.cancel_run(run_id)
    await st.cleanup_preview_sandbox(run_id)
    try:
        await st.repo.delete_run(run_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return RunDeleteResponse(deleted=run_id)


@api_router.post("/chats/purge-test-runs", response_model=PurgeTestRunsResponse)
async def purge_test_runs(request: Request) -> PurgeTestRunsResponse:
    st = _state(request)
    user_id = _current_user_id(request)
    runs = await st.repo.list_runs(owner_user_id=_run_owner_filter(st, user_id))
    deleted_ids: list[str] = []
    for run in runs:
        thread = await st.repo.get_thread(f"chat_{run.id}")
        if thread is None:
            await st.repo.delete_run(run.id)
            deleted_ids.append(run.id)
    return PurgeTestRunsResponse(
        deleted_count=len(deleted_ids),
        deleted_run_ids=deleted_ids,
    )


@api_router.get("/runs/{run_id}/messages", response_model=list[MessageRecord])
async def list_run_messages(run_id: str, request: Request) -> list[MessageRecord]:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    return await st.repo.list_messages(f"chat_{run_id}")


async def _run_orchestrator_chat_turn(
    st: DaemonState,
    run: RunRecord,
    thread_id: str,
    *,
    user_id: str = "local",
) -> MessageRecord:
    """Invoke the Layer 1 Orchestrator (single-shot) using its configured key/subscription."""
    store = st.resolve_user_store()
    models_cfg = ensure_subscription_provider(await store.load_models(user_id))
    proj_cfg = await store.load_project(user_id)
    roster = await store.load_roster(user_id)
    registry = await store.load_keys_registry(user_id)
    secret_reader = await store.build_secret_reader(user_id)

    orch_slot = next(
        (s for s in roster.agents if s.layer == 1 and s.enabled),
        None,
    )
    history = await st.repo.list_messages(thread_id)
    llm_messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                f"You are Foundry's Layer 1 Project Orchestrator for project '{run.project_id}' "
                f"(run {run.id}, phase={run.phase}). Respond concisely and concretely."
            ),
        }
    ]
    for item in history[-10:]:
        role = "user" if item.from_id == "human" else "assistant"
        llm_messages.append({"role": role, "content": item.body})

    provider_override: str | None = None
    model_override: str | None = None
    key_ref_override: str | None = None
    profile_label = orch_slot.model_profile if orch_slot else "@planner"

    if orch_slot is not None:
        if orch_slot.auth_source == "openai_subscription":
            provider_override = "openai_subscription_cli"
            model_override = orch_slot.model_name or "gpt-5"
        elif orch_slot.auth_source == "api_key" and orch_slot.api_key_var:
            entry = next((k for k in registry.keys if k.name == orch_slot.api_key_var), None)
            if entry is not None:
                models_cfg, provider_override = _ensure_key_provider_in_models(models_cfg, entry)
                key_ref_override = entry.key_ref
                cat = get_provider_catalog_entry(entry.provider)
                default_m = cat.models[0] if cat and cat.models else None
                model_override = orch_slot.model_name or default_m

    gateway = ModelGateway(
        models_cfg,
        vault=secret_reader,
        data_policy=proj_cfg.data_policy,
    )
    gw_req = GatewayRequest(
        role="orchestrator",
        messages=llm_messages,
        tools=[],
        max_tokens=1024,
        key_ref_override=key_ref_override,
        provider_override=provider_override,
        model_override=model_override,
    )
    try:
        resp = await gateway.complete(gw_req)
        reply_text = resp.content.strip() or "(Empty response from model)"
        await st.repo.record_llm_call(
            run_id=run.id,
            provider=resp.provider_id,
            model=resp.model,
            profile=profile_label,
            transport=str(resp.transport),
            billing_mode=str(resp.billing_mode),
            input_tokens=resp.tokens_in,
            cached_tokens=resp.tokens_cached,
            output_tokens=resp.tokens_out,
            cost_usd=resp.cost_usd,
            est_value_usd=resp.est_value_usd,
            latency_ms=resp.latency_ms,
            replayed=resp.replayed,
            prompt_hash=resp.prompt_hash,
        )
    except (GatewayPolicyError, TransportError, VaultError, ValueError) as exc:
        reply_text = f"[Orchestrator gateway notice] {exc}"
    finally:
        await gateway.aclose()

    reply_msg = await st.repo.post_message(
        thread_id=thread_id,
        from_id="orchestrator",
        to_id="human",
        body=reply_text,
    )
    await st.repo.emit_event(
        run_id=run.id,
        event_type="chat.message_posted",
        subject_id=reply_msg.id,
        payload={
            "thread_id": thread_id,
            "message_id": reply_msg.id,
            "from_id": "orchestrator",
            "body": reply_msg.body,
        },
    )
    return reply_msg


@api_router.post("/runs/{run_id}/messages", response_model=MessageRecord)
async def create_run_message(
    run_id: str,
    body: ChatMessageCreateRequest,
    request: Request,
) -> MessageRecord:
    st = _state(request)
    user_id = _current_user_id(request)
    run = await _require_run_access(st, run_id, user_id)

    cleaned = body.body.strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Message body cannot be empty")

    thread_id = f"chat_{run_id}"
    await st.repo.ensure_thread(
        run_id=run_id,
        kind="human_chat",
        subject_id=_derive_chat_title(cleaned),
        thread_id=thread_id,
    )
    msg = await st.repo.post_message(
        thread_id=thread_id,
        from_id=body.from_id,
        to_id="orchestrator" if body.from_id == "human" else "human",
        body=cleaned,
    )
    await st.repo.emit_event(
        run_id=run.id,
        event_type="chat.message_posted",
        subject_id=msg.id,
        payload={
            "thread_id": thread_id,
            "message_id": msg.id,
            "from_id": msg.from_id,
            "body": msg.body,
        },
    )
    if body.invoke_orchestrator and body.from_id == "human":
        await _run_orchestrator_chat_turn(st, run, thread_id, user_id=user_id)
    await st.relay.flush_once()
    return msg


@api_router.get("/runs/{run_id}", response_model=RunRecord)
async def get_run(run_id: str, request: Request) -> RunRecord:
    st = _state(request)
    return await _require_run_access(st, run_id, _current_user_id(request))


async def _transition_run(
    request: Request,
    run_id: str,
    phase: str,
    event_type: str,
    *,
    ended: bool = False,
) -> RunControlResponse:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    try:
        updated = await st.repo.update_run_phase(run_id, phase, ended=ended)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await st.repo.emit_event(
        run_id=run_id,
        event_type=event_type,
        subject_id=run_id,
        payload={"run_id": run_id, "phase": updated.phase},
    )
    await st.relay.flush_once()
    return RunControlResponse(run_id=updated.id, phase=updated.phase, ended_at=updated.ended_at)


@api_router.post("/runs/{run_id}/start", response_model=RunControlResponse)
async def start_run_orchestration(
    run_id: str,
    request: Request,
    body: RunStartOrchestrationRequest | None = None,
) -> RunControlResponse:
    st = _state(request)
    user_id = _current_user_id(request)
    run = await _require_run_access(st, run_id, user_id)
    if st.orchestrator is None:
        raise HTTPException(status_code=503, detail="Live run orchestrator is not configured.")
    msgs = await st.repo.list_messages(f"chat_{run_id}")
    first_human = next((m.body for m in msgs if m.from_id == "human"), "")
    spec = first_human or f"Build {run.project_id}"
    exec_mode = body.execution_mode if body is not None else "auto"
    try:
        started = await st.orchestrator.launch_run(
            run_id,
            user_id,
            spec=spec,
            app_name=run.project_id,
            task_slug=run.project_id,
            execution_mode=exec_mode,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    if started:
        run = await st.repo.update_run_phase(run_id, "planning")
        await st.repo.emit_event(
            run_id=run_id,
            event_type="run.started",
            subject_id=run_id,
            payload={"run_id": run_id, "phase": run.phase},
        )
        await st.relay.flush_once()
    return RunControlResponse(run_id=run.id, phase=run.phase, ended_at=run.ended_at)


@api_router.post("/runs/{run_id}/pause", response_model=RunControlResponse)
async def pause_run(run_id: str, request: Request) -> RunControlResponse:
    return await _transition_run(request, run_id, "paused", "run.paused")


@api_router.post("/runs/{run_id}/resume", response_model=RunControlResponse)
async def resume_run(run_id: str, request: Request) -> RunControlResponse:
    st = _state(request)
    user_id = _current_user_id(request)
    resp = await _transition_run(request, run_id, "building", "run.resumed")
    if st.orchestrator is not None:
        contracts = await st.repo.list_contracts(run_id)
        decisions_list = await st.repo.list_decisions(run_id=run_id)
        if contracts or decisions_list:
            await st.orchestrator.resume_run(run_id, user_id)
        else:
            run = await st.repo.get_run(run_id)
            msgs = await st.repo.list_messages(f"chat_{run_id}")
            spec = next((m.body for m in msgs if m.from_id == "human"), f"Build {run.project_id}")
            await st.orchestrator.launch_run(
                run_id,
                user_id,
                spec=spec,
                app_name=run.project_id,
                task_slug=run.project_id,
            )
    return resp


@api_router.post("/runs/{run_id}/stop", response_model=RunControlResponse)
async def stop_run(run_id: str, request: Request) -> RunControlResponse:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    if st.orchestrator is not None:
        await st.orchestrator.cancel_run(run_id)
    await st.cleanup_preview_sandbox(run_id)
    return await _transition_run(request, run_id, "stopped", "run.stopped", ended=True)


@api_router.get("/runs/{run_id}/agents", response_model=list[AgentRecord])
async def list_agents(run_id: str, request: Request) -> list[AgentRecord]:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    return await st.repo.list_agents(run_id)


@api_router.post("/runs/{run_id}/agents", response_model=AgentRecord)
async def add_run_agent(
    run_id: str,
    body: RunAgentCreateRequest,
    request: Request,
) -> AgentRecord:
    st = _state(request)
    user_id = _current_user_id(request)
    await _require_run_access(st, run_id, user_id)

    norm_profile = f"@{body.model_profile.strip().lstrip('@')}"
    store = st.resolve_user_store()
    models_cfg = await store.load_models(user_id)
    if norm_profile not in models_cfg.profiles:
        raise HTTPException(status_code=400, detail=f"Unknown model profile: {norm_profile}")

    agent = await st.repo.register_agent(
        run_id=run_id,
        role=body.role,
        domain=body.domain.strip() if body.domain and body.domain.strip() else None,
        parent_agent_id=body.parent_agent_id,
        model_profile=norm_profile,
        graph_thread_id=f"{run_id}:agent:{str(ULID()).lower()[:8]}",
    )
    await st.repo.emit_event(
        run_id=run_id,
        event_type="agent.registered",
        subject_id=agent.id,
        payload={"role": agent.role, "domain": agent.domain, "model_profile": agent.model_profile},
    )
    await st.relay.flush_once()
    return agent


@api_router.delete("/runs/{run_id}/agents/{agent_id}", response_model=AgentRecord)
async def remove_run_agent(run_id: str, agent_id: str, request: Request) -> AgentRecord:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    try:
        agent = await st.repo.get_agent(agent_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if agent.run_id != run_id:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} does not belong to {run_id}")
    updated = await st.repo.update_agent_status(agent_id, "removed")
    await st.repo.emit_event(
        run_id=run_id,
        event_type="agent.removed",
        subject_id=agent_id,
        payload={"agent_id": agent_id, "role": updated.role},
    )
    await st.relay.flush_once()
    return updated


@api_router.get("/runs/{run_id}/tasks", response_model=list[TaskRecord])
async def list_tasks(
    run_id: str,
    request: Request,
    wave: int | None = Query(default=None),
) -> list[TaskRecord]:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    return await st.repo.list_tasks(run_id, wave=wave)


@api_router.get("/tasks/{task_id}", response_model=TaskDetailResponse)
async def get_task_detail(task_id: str, request: Request) -> TaskDetailResponse:
    st = _state(request)
    try:
        task = await st.repo.get_task(task_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await _require_run_access(st, task.run_id, _current_user_id(request))
    write_set = await st.repo.get_task_write_sets(task_id)
    deps = await st.repo.get_task_dependencies(task_id)
    active_res = [
        r for r in await st.repo.list_active_reservations(task.run_id) if r.task_id == task_id
    ]
    return TaskDetailResponse(
        task=task,
        write_set=write_set,
        dependencies=deps,
        reservations=active_res,
    )


@api_router.get("/runs/{run_id}/reservations", response_model=list[WriteReservationRecord])
async def list_reservations(
    run_id: str,
    request: Request,
    include_expired: bool = Query(default=False),
) -> list[WriteReservationRecord]:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    return await st.repo.list_active_reservations(run_id, include_expired=include_expired)


@api_router.get("/runs/{run_id}/contracts", response_model=list[ContractRecord])
async def list_contracts(run_id: str, request: Request) -> list[ContractRecord]:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    return await st.repo.list_contracts(run_id)


@api_router.get("/contracts/{contract_id}/versions", response_model=ContractVersionsResponse)
async def get_contract_versions(contract_id: str, request: Request) -> ContractVersionsResponse:
    st = _state(request)
    try:
        ctr = await st.repo.get_contract_by_id(contract_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await _require_run_access(st, ctr.run_id, _current_user_id(request))
    versions = await st.repo.list_contract_versions(contract_id)
    return ContractVersionsResponse(
        contract_id=ctr.id,
        name=ctr.name,
        domain=ctr.domain,
        kind=ctr.kind,
        status=ctr.status,
        current_version=ctr.current_version,
        versions=versions,
    )


@api_router.get("/runs/{run_id}/decisions", response_model=list[DecisionRecord])
async def list_decisions(
    run_id: str,
    request: Request,
    status: str | None = Query(default=None),
) -> list[DecisionRecord]:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    return await st.repo.list_decisions(run_id=run_id, status=status)


@api_router.get("/runs/{run_id}/notes", response_model=list[NoteRecord])
async def list_run_notes(
    run_id: str,
    request: Request,
    feature: str | None = Query(default=None),
) -> list[NoteRecord]:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    return await st.repo.list_notes(run_id, feature=feature)


async def _create_run_note(
    run_id: str,
    body: NoteCreateRequest,
    request: Request,
) -> NoteRecord:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))

    cleaned = body.body.strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Note body cannot be empty")

    note = await st.repo.post_note(
        run_id=run_id,
        kind=body.kind,
        body=cleaned,
        task_id=body.task_id,
        feature=body.feature,
    )
    await st.repo.emit_event(
        run_id=run_id,
        event_type="run.note_logged",
        subject_id=note.id,
        payload={
            "note_id": note.id,
            "kind": note.kind,
            "body": note.body,
            "task_id": note.task_id,
            "feature": note.feature,
        },
    )
    await st.relay.flush_once()
    return note


@api_router.post("/runs/{run_id}/notes", response_model=NoteRecord)
async def create_run_note(
    run_id: str,
    body: NoteCreateRequest,
    request: Request,
) -> NoteRecord:
    return await _create_run_note(run_id, body, request)


@api_router.post("/runs/{run_id}/chat", response_model=NoteRecord)
async def post_run_chat(
    run_id: str,
    body: NoteCreateRequest,
    request: Request,
) -> NoteRecord:
    return await _create_run_note(run_id, body, request)


@api_router.post("/decisions/{decision_id}/resolve", response_model=DecisionRecord)
async def resolve_decision(
    decision_id: str,
    body: DecisionResolveRequest,
    request: Request,
) -> DecisionRecord:
    st = _state(request)
    try:
        existing = await st.repo.get_decision(decision_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await _require_run_access(st, existing.run_id, _current_user_id(request))
    choice = body.choice if body.choice is not None else body.answer
    try:
        resolved = await st.decisions.resolve(
            decision_id,
            action=body.action,
            choice=choice,
            feedback=body.feedback,
            decided_by=body.decided_by,
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StaleWriteError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await st.relay.flush_once()
    if st.orchestrator is not None:
        remaining = await st.repo.list_decisions(run_id=existing.run_id, status="pending")
        if not remaining:
            await st.orchestrator.resume_run(existing.run_id, _current_user_id(request))
    return resolved


def _bucket_calls(
    calls: list[LlmCallRecord],
    key_fn: Any,
) -> list[ModelCostBucket]:
    grouped: dict[str, list[LlmCallRecord]] = defaultdict(list)
    for call in calls:
        grouped[str(key_fn(call))].append(call)
    buckets: list[ModelCostBucket] = []
    for key, items in sorted(grouped.items()):
        buckets.append(
            ModelCostBucket(
                key=key,
                calls=len(items),
                input_tokens=sum(c.input_tokens for c in items),
                cached_tokens=sum(c.cached_tokens for c in items),
                output_tokens=sum(c.output_tokens for c in items),
                cost_usd=round(sum(c.cost_usd for c in items), 6),
                est_value_usd=round(sum(c.est_value_usd for c in items), 6),
            )
        )
    return buckets


@api_router.get("/runs/{run_id}/costs", response_model=CostsSummaryResponse)
async def get_run_costs(run_id: str, request: Request) -> CostsSummaryResponse:
    st = _state(request)
    run = await _require_run_access(st, run_id, _current_user_id(request))
    calls = await st.repo.list_llm_calls(run_id)
    total_in = sum(c.input_tokens for c in calls)
    total_cached = sum(c.cached_tokens for c in calls)
    hit_rate = round(total_cached / total_in, 4) if total_in > 0 else 0.0
    return CostsSummaryResponse(
        run_id=run_id,
        budget_usd=run.budget_usd,
        spent_usd=run.spent_usd,
        total_call_cost_usd=round(sum(c.cost_usd for c in calls), 6),
        total_est_value_usd=round(sum(c.est_value_usd for c in calls), 6),
        call_count=len(calls),
        cache_hit_rate=hit_rate,
        by_model=_bucket_calls(calls, lambda c: f"{c.provider}/{c.model}"),
        by_profile=_bucket_calls(calls, lambda c: c.profile),
        calls=calls,
    )


@api_router.get("/runs/{run_id}/metrics", response_model=MetricsSummaryResponse)
async def get_run_metrics(run_id: str, request: Request) -> MetricsSummaryResponse:
    st = _state(request)
    run = await _require_run_access(st, run_id, _current_user_id(request))
    tasks = await st.repo.list_tasks(run_id)
    reservations = await st.repo.list_active_reservations(run_id)
    contracts = await st.repo.list_contracts(run_id)
    pending_decisions = await st.repo.list_decisions(run_id=run_id, status="pending")
    features = await st.repo.list_features(run_id)
    events = await st.repo.list_events_after(0, run_id=run_id)

    by_status: dict[str, int] = defaultdict(int)
    for t in tasks:
        by_status[t.status.value] += 1

    return MetricsSummaryResponse(
        run_id=run_id,
        phase=run.phase,
        tasks_total=len(tasks),
        tasks_by_status=dict(sorted(by_status.items())),
        total_attempts=sum(t.attempt for t in tasks),
        total_contract_reopens=sum(t.contract_reopens for t in tasks),
        active_reservations=len(reservations),
        contracts_count=len(contracts),
        pending_decisions=len(pending_decisions),
        dispute_rounds_total=sum(f.dispute_rounds for f in features),
        features=[
            FeatureMetricsSummary(
                name=f.name,
                status=f.status,
                budget_blackbox_tests_usd=f.budget_blackbox_tests_usd,
                spent_blackbox_tests_usd=f.spent_blackbox_tests_usd,
                dispute_rounds=f.dispute_rounds,
            )
            for f in features
        ],
        events_count=len(events),
    )


@api_router.get("/settings/catalog", response_model=ProviderCatalogResponse)
async def get_settings_catalog() -> ProviderCatalogResponse:
    return ProviderCatalogResponse(providers=list_provider_catalog())


@api_router.get("/settings/providers", response_model=dict[str, ProviderConfig])
async def get_settings_providers(request: Request) -> dict[str, ProviderConfig]:
    st = _state(request)
    models_cfg = await st.resolve_user_store().load_models(_current_user_id(request))
    return models_cfg.providers


@api_router.get("/settings/models", response_model=ModelsConfig)
async def get_settings_models(request: Request) -> ModelsConfig:
    st = _state(request)
    return ensure_subscription_provider(
        await st.resolve_user_store().load_models(_current_user_id(request))
    )


@api_router.put("/settings/models/assignments", response_model=ModelsConfig)
async def update_model_assignments(
    body: ModelAssignmentsUpdate,
    request: Request,
) -> ModelsConfig:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    cfg = ensure_subscription_provider(await store.load_models(user_id))
    merged_roles = {**cfg.assignments.roles, **body.roles}
    try:
        updated = ModelsConfig(
            providers=cfg.providers,
            profiles=cfg.profiles,
            assignments=cfg.assignments.model_copy(update={"roles": merged_roles}),
            policies=cfg.policies,
        )
        await store.save_models(user_id, updated)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return updated


@api_router.put("/settings/models/profiles", response_model=ModelsConfig)
async def upsert_model_profile(
    body: ModelProfileUpsertRequest,
    request: Request,
) -> ModelsConfig:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    cfg = ensure_subscription_provider(await store.load_models(user_id))
    norm_profile = f"@{body.profile_name.strip().lstrip('@')}"
    if not norm_profile or len(norm_profile) < 2:
        raise HTTPException(status_code=400, detail="Profile name must not be empty")
    model_id = body.model.strip()
    if not model_id:
        raise HTTPException(status_code=400, detail="Model name cannot be empty")

    target_provider_id: str
    resolved_family: str | None = None

    if body.auth_source == "openai_subscription":
        target_provider_id = "openai_subscription_cli"
        resolved_family = "openai"
        if not is_model_compatible_with_provider("openai_codex_cli", model_id):
            raise HTTPException(
                status_code=400,
                detail=f"Model '{model_id}' is not supported by OpenAI Subscription (Codex CLI).",
            )
    elif body.auth_source == "api_key":
        if not body.api_key_var:
            raise HTTPException(status_code=400, detail="api_key_var is required for api_key mode")
        try:
            norm_key = normalize_api_key_var_name(body.api_key_var)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        registry = await store.load_keys_registry(user_id)
        key_entry = next((k for k in registry.keys if k.name == norm_key), None)
        if key_entry is None:
            raise HTTPException(status_code=400, detail=f"Unknown API key variable '{norm_key}'")
        if not is_model_compatible_with_provider(key_entry.provider, model_id):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Model '{model_id}' is not compatible with "
                    f"{_provider_label(key_entry.provider)} key '{key_entry.name}'."
                ),
            )
        cfg, target_provider_id = _ensure_key_provider_in_models(cfg, key_entry)
        resolved_family = cfg.providers[target_provider_id].family
    else:
        raw_prov = (body.provider or "").strip()
        if raw_prov in cfg.providers:
            target_provider_id = raw_prov
            cat = get_provider_catalog_entry(raw_prov)
            check_id = cat.id if cat else raw_prov
            if not is_model_compatible_with_provider(check_id, model_id):
                raise HTTPException(
                    status_code=400,
                    detail=f"Model '{model_id}' is not compatible with provider '{raw_prov}'.",
                )
            resolved_family = cfg.providers[target_provider_id].family
        else:
            cat = get_provider_catalog_entry(raw_prov) if raw_prov else None
            if cat is None:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown provider '{raw_prov}'",
                )
            if not is_model_compatible_with_provider(cat.id, model_id):
                raise HTTPException(
                    status_code=400,
                    detail=f"Model '{model_id}' is not compatible with provider '{cat.label}'.",
                )
            target_provider_id = cat.default_provider_id
            if target_provider_id not in cfg.providers:
                cfg = cfg.model_copy(
                    update={
                        "providers": {
                            **cfg.providers,
                            target_provider_id: provider_config_from_catalog(cat),
                        }
                    }
                )
            resolved_family = cat.family

    new_profile = ModelProfile(
        provider=target_provider_id,
        model=model_id,
        family=resolved_family,
        price=TokenPrice(
            **{
                "in": body.input_per_m,
                "cached_in": body.cached_input_per_m,
                "out": body.output_per_m,
            }
        ),
        fallbacks=[f"@{fb.strip().lstrip('@')}" for fb in body.fallbacks if fb.strip()],
    )
    updated_profiles = {**cfg.profiles, norm_profile: new_profile}
    try:
        updated = ModelsConfig(
            providers=cfg.providers,
            profiles=updated_profiles,
            assignments=cfg.assignments,
            policies=cfg.policies,
        )
        await store.save_models(user_id, updated)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return updated


@api_router.delete("/settings/models/profiles/{profile_name}", response_model=ModelsConfig)
async def delete_model_profile(profile_name: str, request: Request) -> ModelsConfig:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    cfg = ensure_subscription_provider(await store.load_models(user_id))
    norm = f"@{profile_name.strip().lstrip('@')}"
    if norm not in cfg.profiles:
        raise HTTPException(status_code=404, detail=f"Model profile not found: {norm}")
    assigned_roles = [r for r, p in cfg.assignments.roles.items() if p == norm]
    if assigned_roles:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot delete {norm}: still assigned to role(s) {', '.join(assigned_roles)}.",
        )
    if norm in {cfg.assignments.project_default, cfg.assignments.global_default}:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot delete {norm}: configured as project/global default.",
        )
    remaining_profiles = {}
    for k, prof in cfg.profiles.items():
        if k == norm:
            continue
        cleaned_fbs = [fb for fb in prof.fallbacks if fb != norm]
        remaining_profiles[k] = prof.model_copy(update={"fallbacks": cleaned_fbs})
    updated = ModelsConfig(
        providers=cfg.providers,
        profiles=remaining_profiles,
        assignments=cfg.assignments,
        policies=cfg.policies,
    )
    await store.save_models(user_id, updated)
    return updated


@api_router.get("/settings/autonomy", response_model=AutonomyConfig)
async def get_settings_autonomy(request: Request) -> AutonomyConfig:
    st = _state(request)
    proj = await st.resolve_user_store().load_project(_current_user_id(request))
    return proj.autonomy


@api_router.put("/settings/autonomy", response_model=AutonomyConfig)
async def update_settings_autonomy(body: AutonomyUpdate, request: Request) -> AutonomyConfig:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    proj = await store.load_project(user_id)
    updates: dict[str, Any] = {}
    if body.preset is not None:
        updates["preset"] = body.preset
    if body.overrides is not None:
        updates["overrides"] = body.overrides
    if body.confidence_threshold is not None:
        updates["confidence_threshold"] = body.confidence_threshold
    new_autonomy = proj.autonomy.model_copy(update=updates)
    updated_proj = proj.model_copy(update={"autonomy": new_autonomy})
    await store.save_project(user_id, updated_proj)
    return new_autonomy


@api_router.get("/settings/data-policy", response_model=DataPolicyConfig)
async def get_settings_data_policy(request: Request) -> DataPolicyConfig:
    st = _state(request)
    proj = await st.resolve_user_store().load_project(_current_user_id(request))
    return proj.data_policy


@api_router.put("/settings/data-policy", response_model=DataPolicyConfig)
async def update_settings_data_policy(
    body: DataPolicyUpdate,
    request: Request,
) -> DataPolicyConfig:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    proj = await store.load_project(user_id)
    new_policy = DataPolicyConfig(
        allow_free_tier=(
            body.allow_free_tier
            if body.allow_free_tier is not None
            else proj.data_policy.allow_free_tier
        ),
        allow_trace_export=(
            body.allow_trace_export
            if body.allow_trace_export is not None
            else proj.data_policy.allow_trace_export
        ),
    )
    updated_proj = proj.model_copy(update={"data_policy": new_policy})
    await store.save_project(user_id, updated_proj)
    return new_policy


@api_router.get("/settings/runtime", response_model=RuntimeSettingsResponse)
async def get_settings_runtime(request: Request) -> RuntimeSettingsResponse:
    st = _state(request)
    if st.storage_mode == "db":
        cfg = default_foundry_config()
        secrets_backends: list[SecretBackendKind] = ["cloud_encrypted"]
    else:
        foundry_path = st.config_dir / "foundry.yaml"
        cfg = (
            load_foundry_config(foundry_path)
            if foundry_path.is_file()
            else default_foundry_config()
        )
        secrets_backends = list(cfg.secrets.backend_order)
    modal_ok = is_modal_configured() or st.sandbox_provider_name == "modal"
    sandbox_name = (
        st.sandbox_provider_name
        if st.sandbox_provider_name != "unconfigured"
        else detect_sandbox_backend(cfg.runtime.sandbox_provider)
    )
    app_name = st.modal_app_name or (ModalSandboxConfig.from_env().app_name if modal_ok else None)
    return RuntimeSettingsResponse(
        server=cfg.server,
        runtime=cfg.runtime,
        embeddings=cfg.embeddings,
        observability=cfg.observability,
        budgets=cfg.budgets,
        secrets_backends=secrets_backends,
        sandbox_provider=sandbox_name,
        modal_configured=modal_ok,
        modal_app_name=app_name,
        default_repo_path=(str(st.default_repo_path) if st.default_repo_path is not None else None),
        blackboard_backend=st.blackboard_backend,
    )


@api_router.get("/repos/inspect", response_model=RepoInspectResponse)
async def inspect_repo_endpoint(
    path: Annotated[str, Query(min_length=1)],
    request: Request,
) -> RepoInspectResponse:
    st = _state(request)
    if st.storage_mode == "db":
        raise HTTPException(
            status_code=400,
            detail="Local repository inspection is disabled in Cloud Web mode.",
        )
    try:
        inspected = await inspect_local_repo(Path(path.strip()))
    except (ValueError, WorkspaceViolationError, GitError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RepoInspectResponse(**inspected.model_dump())


@api_router.get("/settings/acp", response_model=ACPServersResponse)
async def get_settings_acp_servers(request: Request) -> ACPServersResponse:
    st = _state(request)
    available = st.storage_mode != "db"
    return ACPServersResponse(
        available_in_current_mode=available,
        servers=list_acp_servers(available_in_current_mode=available),
    )


@api_router.post("/settings/acp/{agent_id}/probe", response_model=ACPProbeResponse)
async def probe_settings_acp_server(agent_id: str, request: Request) -> ACPProbeResponse:
    st = _state(request)
    if st.storage_mode == "db":
        raise HTTPException(
            status_code=400,
            detail="Local ACP agent runtimes are unavailable in Cloud Web mode (A7-2).",
        )
    cfg = get_acp_server(agent_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"Unknown ACP agent runtime: {agent_id}")
    ok, init_res, err = await probe_acp_server(cfg)
    return ACPProbeResponse(
        agent_id=cfg.id,
        ok=ok,
        server_name=init_res.server_name if init_res else None,
        server_version=init_res.server_version if init_res else None,
        protocol_version=init_res.protocol_version if init_res else None,
        error=err,
    )


@api_router.get("/settings/keys", response_model=ApiKeysStatusResponse)
async def get_settings_keys(request: Request) -> ApiKeysStatusResponse:
    st = _state(request)
    return await st.resolve_user_store().get_keys_status(_current_user_id(request))


@api_router.post("/settings/keys/{key_name}/models", response_model=KeyModelsResponse)
async def discover_settings_key_models(key_name: str, request: Request) -> KeyModelsResponse:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    try:
        norm_name = normalize_api_key_var_name(key_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    registry = await store.load_keys_registry(user_id)
    target = next((item for item in registry.keys if item.name == norm_name), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"API key variable not found: {norm_name}")

    secret: str | None = None
    try:
        secret = await store.get_decrypted_secret(user_id, target.name, target.key_ref)
    except VaultError:
        secret = None

    models_list, source, detail = await discover_provider_models(target.provider, secret)
    return KeyModelsResponse(
        key_name=target.name,
        provider=target.provider,
        provider_label=_provider_label(target.provider),
        models=models_list,
        source=source,
        detail=detail,
    )


async def _build_openai_subscription_status(
    st: DaemonState,
    store: UserConfigStore,
    user_id: str,
) -> OpenAISubscriptionStatusResponse:
    models_cfg = ensure_subscription_provider(await store.load_models(user_id))
    cat = get_provider_catalog_entry("openai_codex_cli")
    model_list = list(cat.models) if cat else ["gpt-5", "gpt-5-codex", "o4-mini", "gpt-4.1"]
    if st.storage_mode == "db":
        return OpenAISubscriptionStatusResponse(
            enabled=False,
            available_in_current_mode=False,
            cli_installed=False,
            cli_path=None,
            cli_version=None,
            models=model_list,
            supports_tool_calling=False,
            policy_note=(
                "OpenAI Subscription (`codex` CLI) runs locally in desktop/CLI mode (Track B). "
                "Cloud Web deployments (Track A) use encrypted official API keys stored per user."
            ),
            setup_hint=(
                "Add an official OpenAI API key in API Keys, or use Foundry Desktop/CLI locally."
            ),
        )
    installed, cli_path, cli_version = await detect_codex_cli()
    return OpenAISubscriptionStatusResponse(
        enabled=bool(models_cfg.policies.allow_openai_subscription_cli),
        available_in_current_mode=True,
        cli_installed=installed,
        cli_path=cli_path,
        cli_version=cli_version,
        models=model_list,
        supports_tool_calling=False,
        policy_note=(
            "Single-shot non-tool execution via your logged-in OpenAI Codex CLI (`codex exec`). "
            "Never reads `~/.codex` OAuth tokens and blocks multi-step tool loops (A7-2)."
        ),
        setup_hint="Install with `npm i -g @openai/codex` and sign in via `codex login`.",
    )


@api_router.get("/settings/subscriptions/openai", response_model=OpenAISubscriptionStatusResponse)
async def get_openai_subscription_status(request: Request) -> OpenAISubscriptionStatusResponse:
    st = _state(request)
    return await _build_openai_subscription_status(
        st,
        st.resolve_user_store(),
        _current_user_id(request),
    )


@api_router.put("/settings/subscriptions/openai", response_model=OpenAISubscriptionStatusResponse)
async def update_openai_subscription_status(
    body: OpenAISubscriptionUpdateRequest,
    request: Request,
) -> OpenAISubscriptionStatusResponse:
    st = _state(request)
    if st.storage_mode == "db":
        raise HTTPException(
            status_code=400,
            detail=(
                "OpenAI Subscription (Codex CLI) is unavailable in Cloud Web mode (A7-2). "
                "Add an official API key in API Keys or run Foundry Desktop/CLI locally."
            ),
        )
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    cfg = ensure_subscription_provider(await store.load_models(user_id))
    updated_policies = cfg.policies.model_copy(
        update={"allow_openai_subscription_cli": body.enabled}
    )
    updated = cfg.model_copy(update={"policies": updated_policies})
    await store.save_models(user_id, updated)
    return await _build_openai_subscription_status(st, store, user_id)


@api_router.post("/settings/test-connection", response_model=TestConnectionResponse)
async def test_settings_connection(
    body: TestConnectionRequest,
    request: Request,
) -> TestConnectionResponse:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    models_cfg = ensure_subscription_provider(await store.load_models(user_id))
    proj_cfg = await store.load_project(user_id)
    secret_reader = await store.build_secret_reader(user_id)
    model_id = body.model.strip()

    if body.auth_source == "openai_subscription":
        if st.storage_mode == "db":
            raise HTTPException(
                status_code=400,
                detail=(
                    "OpenAI Subscription (Codex CLI) is unavailable in Cloud Web mode (A7-2). "
                    "Test a saved API key instead."
                ),
            )
        if not is_model_compatible_with_provider("openai_codex_cli", model_id):
            raise HTTPException(
                status_code=400,
                detail=f"Model '{model_id}' is not supported by OpenAI Subscription (Codex CLI).",
            )
        provider_override = "openai_subscription_cli"
        key_ref_override = None
        label = "OpenAI Subscription (Codex CLI)"
        transport_label = str(TransportKind.OPENAI_CODEX_CLI)
    else:
        if not body.api_key_var:
            raise HTTPException(status_code=400, detail="api_key_var is required for api_key mode")
        try:
            norm_key = normalize_api_key_var_name(body.api_key_var)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        registry = await store.load_keys_registry(user_id)
        key_entry = next((k for k in registry.keys if k.name == norm_key), None)
        if key_entry is None:
            raise HTTPException(status_code=404, detail=f"API key variable not found: {norm_key}")
        if not is_model_compatible_with_provider(key_entry.provider, model_id):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Model '{model_id}' is not compatible with "
                    f"{_provider_label(key_entry.provider)} key '{key_entry.name}'."
                ),
            )
        models_cfg, provider_override = _ensure_key_provider_in_models(models_cfg, key_entry)
        key_ref_override = key_entry.key_ref
        label = _provider_label(key_entry.provider)
        transport_label = str(models_cfg.providers[provider_override].transport)

    gateway = ModelGateway(
        models_cfg,
        vault=secret_reader,
        data_policy=proj_cfg.data_policy,
    )
    gw_req = GatewayRequest(
        role="orchestrator",
        messages=[{"role": "user", "content": body.prompt}],
        tools=[],
        max_tokens=128,
        key_ref_override=key_ref_override,
        provider_override=provider_override,
        model_override=model_id,
    )
    try:
        resp = await gateway.complete(gw_req)
        return TestConnectionResponse(
            ok=True,
            provider=label,
            model=resp.model,
            transport=str(resp.transport),
            latency_ms=resp.latency_ms,
            reply_preview=resp.content.strip()[:240],
        )
    except (GatewayPolicyError, TransportError, VaultError) as exc:
        return TestConnectionResponse(
            ok=False,
            provider=label,
            model=model_id,
            transport=transport_label,
            error=str(exc),
        )
    finally:
        await gateway.aclose()


@api_router.post("/settings/vault/unlock", response_model=ApiKeysStatusResponse)
async def unlock_settings_vault(
    body: VaultUnlockRequest,
    request: Request,
) -> ApiKeysStatusResponse:
    st = _state(request)
    store = st.resolve_user_store()
    try:
        return await store.unlock_vault(_current_user_id(request), body.passphrase)
    except VaultError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@api_router.post("/settings/keys", response_model=ApiKeyPublicRecord)
async def upsert_settings_key(
    body: ApiKeyCreateRequest,
    request: Request,
) -> ApiKeyPublicRecord:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    try:
        return await store.upsert_key(
            user_id,
            name=body.name,
            secret=body.secret,
            provider=body.provider,
            passphrase=body.passphrase,
        )
    except (ValueError, VaultError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@api_router.delete("/settings/keys/{key_name}")
async def delete_settings_key(key_name: str, request: Request) -> dict[str, str]:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    try:
        norm_name = normalize_api_key_var_name(key_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        deleted = await store.delete_key(user_id, norm_name)
    except VaultError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail=f"API key variable not found: {norm_name}")

    roster = await store.load_roster(user_id)
    updated_agents = [
        slot.model_copy(
            update={"auth_source": "profile_default", "api_key_var": None, "model_name": None}
        )
        if slot.api_key_var == norm_name
        else slot
        for slot in roster.agents
    ]
    await store.save_roster(user_id, AgentRosterConfig(agents=updated_agents))
    return {"deleted": norm_name}


async def _validate_slot_refs(
    store: UserConfigStore,
    user_id: str,
    slot: AgentSlotConfig,
    existing_slots: list[AgentSlotConfig],
    *,
    cloud_mode: bool = False,
) -> None:
    models_cfg = ensure_subscription_provider(await store.load_models(user_id))
    if slot.model_profile not in models_cfg.profiles:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown model profile '{slot.model_profile}'",
        )
    if slot.auth_source == "acp_agent":
        if cloud_mode:
            raise HTTPException(
                status_code=400,
                detail="ACP local agent runtimes are unavailable in Cloud Web mode (A7-2).",
            )
        if not slot.acp_agent_id or get_acp_server(slot.acp_agent_id) is None:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown ACP agent runtime '{slot.acp_agent_id}'.",
            )
    elif slot.auth_source == "api_key":
        if not slot.api_key_var:
            raise HTTPException(
                status_code=400,
                detail="api_key_var is required when auth_source is 'api_key'",
            )
        registry = await store.load_keys_registry(user_id)
        key_entry = next((k for k in registry.keys if k.name == slot.api_key_var), None)
        if key_entry is None:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown API key variable '{slot.api_key_var}'",
            )
        if slot.model_name and not is_model_compatible_with_provider(
            key_entry.provider, slot.model_name
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Model '{slot.model_name}' is not compatible with "
                    f"{_provider_label(key_entry.provider)} key '{key_entry.name}'."
                ),
            )
    elif (
        slot.auth_source == "openai_subscription"
        and slot.model_name
        and not is_model_compatible_with_provider("openai_codex_cli", slot.model_name)
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Model '{slot.model_name}' is not supported by OpenAI Subscription (Codex CLI)."
            ),
        )
    if slot.parent_id is not None:
        if slot.parent_id == slot.id:
            raise HTTPException(status_code=400, detail="Agent cannot be its own parent")
        parent = next((item for item in existing_slots if item.id == slot.parent_id), None)
        if parent is None:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown parent agent '{slot.parent_id}'",
            )
        if int(parent.layer) != int(slot.layer) - 1:
            raise HTTPException(
                status_code=400,
                detail=f"Layer {slot.layer} agent must have a Layer {int(slot.layer) - 1} parent",
            )


@api_router.get("/settings/agents", response_model=AgentRosterConfig)
async def get_settings_agents(request: Request) -> AgentRosterConfig:
    st = _state(request)
    return await st.resolve_user_store().load_roster(_current_user_id(request))


@api_router.post("/settings/agents", response_model=AgentRosterConfig)
async def create_settings_agent(
    body: AgentSlotCreateRequest,
    request: Request,
) -> AgentRosterConfig:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    roster = await store.load_roster(user_id)
    slot_id = f"l{body.layer}_{str(ULID()).lower()[:8]}"
    try:
        slot = AgentSlotConfig(
            id=slot_id,
            name=body.name.strip(),
            layer=body.layer,
            role=body.role,
            domain=body.domain,
            parent_id=body.parent_id,
            model_profile=body.model_profile,
            auth_source=body.auth_source,
            api_key_var=body.api_key_var,
            acp_agent_id=body.acp_agent_id,
            model_name=body.model_name,
            enabled=body.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await _validate_slot_refs(
        store,
        user_id,
        slot,
        roster.agents,
        cloud_mode=st.storage_mode == "db",
    )
    updated = AgentRosterConfig(agents=[*roster.agents, slot])
    await store.save_roster(user_id, updated)
    return updated


@api_router.put("/settings/agents/{agent_id}", response_model=AgentRosterConfig)
async def update_settings_agent(
    agent_id: str,
    body: AgentSlotUpdateRequest,
    request: Request,
) -> AgentRosterConfig:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    roster = await store.load_roster(user_id)
    current = next((item for item in roster.agents if item.id == agent_id), None)
    if current is None:
        raise HTTPException(status_code=404, detail=f"Agent slot not found: {agent_id}")

    patch: dict[str, Any] = {}
    if body.name is not None:
        patch["name"] = body.name.strip()
    if body.layer is not None:
        patch["layer"] = body.layer
    if body.role is not None:
        patch["role"] = body.role
    if body.clear_domain:
        patch["domain"] = None
    elif body.domain is not None:
        patch["domain"] = body.domain
    if body.clear_parent:
        patch["parent_id"] = None
    elif body.parent_id is not None:
        patch["parent_id"] = body.parent_id
    if body.model_profile is not None:
        patch["model_profile"] = body.model_profile
    if body.auth_source is not None:
        patch["auth_source"] = body.auth_source
    if body.clear_api_key:
        patch["api_key_var"] = None
        if body.auth_source is None and current.auth_source == "api_key":
            patch["auth_source"] = "profile_default"
    elif body.api_key_var is not None:
        patch["api_key_var"] = body.api_key_var
        if body.auth_source is None:
            patch["auth_source"] = "api_key"
    if body.clear_acp_agent:
        patch["acp_agent_id"] = None
        if body.auth_source is None and current.auth_source == "acp_agent":
            patch["auth_source"] = "profile_default"
    elif body.acp_agent_id is not None:
        patch["acp_agent_id"] = body.acp_agent_id
        if body.auth_source is None:
            patch["auth_source"] = "acp_agent"
    if body.clear_model_name:
        patch["model_name"] = None
    elif body.model_name is not None:
        patch["model_name"] = body.model_name
    if body.enabled is not None:
        patch["enabled"] = body.enabled

    try:
        updated_slot = AgentSlotConfig.model_validate({**current.model_dump(), **patch})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await _validate_slot_refs(
        store,
        user_id,
        updated_slot,
        roster.agents,
        cloud_mode=st.storage_mode == "db",
    )
    new_list = [updated_slot if item.id == agent_id else item for item in roster.agents]
    updated = AgentRosterConfig(agents=new_list)
    await store.save_roster(user_id, updated)
    return updated


@api_router.delete("/settings/agents/{agent_id}", response_model=AgentRosterConfig)
async def delete_settings_agent(agent_id: str, request: Request) -> AgentRosterConfig:
    st = _state(request)
    user_id = _current_user_id(request)
    store = st.resolve_user_store()
    roster = await store.load_roster(user_id)
    if not any(item.id == agent_id for item in roster.agents):
        raise HTTPException(status_code=404, detail=f"Agent slot not found: {agent_id}")

    remaining: list[AgentSlotConfig] = []
    for item in roster.agents:
        if item.id == agent_id:
            continue
        if item.parent_id == agent_id:
            remaining.append(item.model_copy(update={"parent_id": None}))
        else:
            remaining.append(item)

    updated = AgentRosterConfig(agents=remaining)
    await store.save_roster(user_id, updated)
    return updated


async def _prepare_preview_workspace(st: DaemonState, run: RunRecord) -> Path:
    """Create an isolated, .git-free workspace directory for launching a live preview sandbox."""
    ws_dir = Path(tempfile.mkdtemp(prefix=f"foundry-preview-{run.id}-"))
    orch_ws = st.orchestrator.get_run_workspace(run.id) if st.orchestrator is not None else None
    if orch_ws is not None and ((orch_ws / "frontend").is_dir() or (orch_ws / "backend").is_dir()):
        sync_worktree_to_workspace(orch_ws, ws_dir)
        return ws_dir

    snapshot = await st.repo.get_workspace_snapshot(run.id)
    if snapshot is not None:
        hydrate_snapshot_to_dir(snapshot, ws_dir)
        return ws_dir

    if st.storage_mode != "db" and (
        (st.project_dir / "frontend").is_dir() or (st.project_dir / "backend").is_dir()
    ):
        sync_worktree_to_workspace(st.project_dir, ws_dir)
    else:
        pack = get_stack_pack("fastapi-react-postgres")
        pack.scaffold(ws_dir, app_name=run.project_id or "foundry-app")
    return ws_dir


def _build_preview_command(target: Literal["frontend", "backend"], port: int) -> list[str]:
    if target == "backend":
        return [
            "uvicorn",
            "app.main:app",
            "--app-dir",
            "backend",
            "--host",
            "0.0.0.0",  # noqa: S104
            "--port",
            str(port),
        ]
    return [
        "sh",
        "-lc",
        (
            "if [ -x frontend/node_modules/.bin/vite ]; then "
            f"pnpm --dir frontend exec vite --host 0.0.0.0 --port {port}; "
            "else "
            f"python3 -m http.server {port} --directory frontend; "
            "fi"
        ),
    ]


@api_router.get("/preview/{run_id}/url", response_model=PreviewUrlResponse)
async def get_preview_url(
    run_id: str,
    request: Request,
    env: Annotated[PreviewEnv, Query()] = "local",
) -> PreviewUrlResponse:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))

    if env == "sandbox":
        active_sbx = st.active_preview_sandboxes.get(run_id)
        if active_sbx is not None and isinstance(
            st.sandbox_provider, PreviewCapableSandboxProvider
        ):
            try:
                tunnels = await st.sandbox_provider.get_preview_urls(active_sbx)
            except SandboxError as exc:
                return PreviewUrlResponse(
                    run_id=run_id,
                    env="sandbox",
                    url=st.preview_urls.get(run_id, {}).get("sandbox"),
                    available=False,
                    provider=active_sbx.provider,
                    sandbox_id=active_sbx.container_id,
                    detail=str(exc),
                )
            if tunnels:
                port, url = next(iter(sorted(tunnels.items())))
                st.preview_urls.setdefault(run_id, {})["sandbox"] = url
                return PreviewUrlResponse(
                    run_id=run_id,
                    env="sandbox",
                    url=url,
                    available=True,
                    provider=active_sbx.provider,
                    sandbox_id=active_sbx.container_id,
                    port=port,
                )
        resolved = st.preview_urls.get(run_id, {}).get("sandbox")
        detail = (
            None
            if resolved
            else (
                "Cloud sandbox preview not started yet. Click Start Preview to launch a Modal VM."
                if isinstance(st.sandbox_provider, PreviewCapableSandboxProvider)
                else "Set MODAL_TOKEN_ID and MODAL_TOKEN_SECRET to enable cloud sandbox previews."
            )
        )
        return PreviewUrlResponse(
            run_id=run_id,
            env="sandbox",
            url=resolved,
            available=bool(resolved),
            provider=st.sandbox_provider_name,
            detail=detail,
        )

    run_urls = st.preview_urls.get(run_id, {})
    resolved = run_urls.get(env)
    if resolved is None and env == "local" and st.storage_mode != "db":
        resolved = st.default_local_preview_url
    return PreviewUrlResponse(
        run_id=run_id,
        env=env,
        url=resolved,
        available=resolved is not None,
    )


@api_router.post("/preview/{run_id}/sandbox", response_model=PreviewUrlResponse)
async def start_sandbox_preview(
    run_id: str,
    body: PreviewSandboxStartRequest,
    request: Request,
) -> PreviewUrlResponse:
    st = _state(request)
    run = await _require_run_access(st, run_id, _current_user_id(request))
    provider = st.sandbox_provider
    if not isinstance(provider, PreviewCapableSandboxProvider):
        raise HTTPException(
            status_code=503,
            detail=(
                "Cloud preview sandbox provider is not configured. "
                "Set MODAL_TOKEN_ID and MODAL_TOKEN_SECRET."
            ),
        )

    existing = st.active_preview_sandboxes.get(run_id)
    if existing is not None and body.port in existing.preview_urls:
        tunnels = await provider.get_preview_urls(existing, ports=[body.port])
        if body.port in tunnels:
            url = tunnels[body.port]
            st.preview_urls.setdefault(run_id, {})["sandbox"] = url
            return PreviewUrlResponse(
                run_id=run_id,
                env="sandbox",
                url=url,
                available=True,
                provider=existing.provider,
                sandbox_id=existing.container_id,
                port=body.port,
            )

    if existing is not None:
        await st.cleanup_preview_sandbox(run_id)
    elif len(st.active_preview_sandboxes) >= st.max_active_preview_sandboxes:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Maximum active preview sandboxes ({st.max_active_preview_sandboxes}) reached. "
                "Stop another preview first."
            ),
        )

    ws_dir = await _prepare_preview_workspace(st, run)
    st.preview_workspace_dirs[run_id] = ws_dir
    pack = get_stack_pack("fastapi-react-postgres")
    db_env = sandbox_db_env()
    try:
        if isinstance(provider, ModalSandboxProvider):
            sbx = await provider.create(
                f"preview_{run_id}",
                pack.sandbox_image,
                ws_dir,
                db_env,
                preview_ports=[body.port],
                allow_network=False,
            )
        else:
            sbx = await provider.create(
                f"preview_{run_id}",
                pack.sandbox_image,
                ws_dir,
                db_env,
            )
        port, url = await provider.start_preview_server(
            sbx,
            _build_preview_command(body.target, body.port),
            port=body.port,
        )
    except SandboxError as exc:
        await st.cleanup_preview_sandbox(run_id)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception:
        await st.cleanup_preview_sandbox(run_id)
        raise

    st.active_preview_sandboxes[run_id] = sbx
    st.preview_urls.setdefault(run_id, {})["sandbox"] = url
    await st.repo.emit_event(
        run_id=run_id,
        event_type="preview.started",
        subject_id=sbx.container_id,
        payload={
            "provider": sbx.provider,
            "sandbox_id": sbx.container_id,
            "port": port,
            "url": url,
            "target": body.target,
        },
    )
    await st.relay.flush_once()
    return PreviewUrlResponse(
        run_id=run_id,
        env="sandbox",
        url=url,
        available=True,
        provider=sbx.provider,
        sandbox_id=sbx.container_id,
        port=port,
    )


@api_router.delete("/preview/{run_id}/sandbox", response_model=PreviewUrlResponse)
async def stop_sandbox_preview(run_id: str, request: Request) -> PreviewUrlResponse:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    existing = st.active_preview_sandboxes.get(run_id)
    prev_id = existing.container_id if existing is not None else None
    await st.cleanup_preview_sandbox(run_id)
    if run_id in st.preview_urls:
        st.preview_urls[run_id].pop("sandbox", None)
    await st.repo.emit_event(
        run_id=run_id,
        event_type="preview.stopped",
        subject_id=prev_id,
        payload={"provider": st.sandbox_provider_name},
    )
    await st.relay.flush_once()
    return PreviewUrlResponse(
        run_id=run_id,
        env="sandbox",
        url=None,
        available=False,
        provider=st.sandbox_provider_name,
    )


@api_router.get("/runs/{run_id}/files", response_model=WorkspaceFilesResponse)
async def list_run_workspace_files(run_id: str, request: Request) -> WorkspaceFilesResponse:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    orch_ws = st.orchestrator.get_run_workspace(run_id) if st.orchestrator is not None else None
    snapshot = await st.repo.get_workspace_snapshot(run_id)

    if orch_ws is not None and orch_ws.is_dir():
        raw_files = list_workspace_files_from_dir(orch_ws)
        files = [WorkspaceFileEntry.model_validate(item) for item in raw_files]
        return WorkspaceFilesResponse(
            run_id=run_id,
            source="live",
            head_sha=snapshot.head_sha if snapshot else None,
            base_sha=snapshot.base_sha if snapshot else None,
            file_count=len(files),
            total_bytes=sum(f.size for f in files),
            updated_at=snapshot.updated_at if snapshot else None,
            files=files,
        )

    if snapshot is not None:
        files = [WorkspaceFileEntry.model_validate(item) for item in snapshot.manifest]
        return WorkspaceFilesResponse(
            run_id=run_id,
            source="snapshot",
            head_sha=snapshot.head_sha,
            base_sha=snapshot.base_sha,
            file_count=len(files),
            total_bytes=sum(f.size for f in files),
            updated_at=snapshot.updated_at,
            files=files,
        )

    return WorkspaceFilesResponse(run_id=run_id, source="empty")


@api_router.get("/runs/{run_id}/files/content", response_model=WorkspaceFileContentResponse)
async def get_run_workspace_file_content(
    run_id: str,
    path: Annotated[str, Query(min_length=1)],
    request: Request,
) -> WorkspaceFileContentResponse:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))

    try:
        norm = normalize_repo_path(path)
    except WorkspaceViolationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    orch_ws = st.orchestrator.get_run_workspace(run_id) if st.orchestrator is not None else None
    snapshot = await st.repo.get_workspace_snapshot(run_id)

    try:
        if orch_ws is not None and orch_ws.is_dir():
            content, size, is_binary, truncated = read_workspace_file_from_dir(orch_ws, norm)
        elif snapshot is not None:
            content, size, is_binary, truncated = read_workspace_file_from_snapshot(snapshot, norm)
        else:
            raise HTTPException(status_code=404, detail="No workspace files generated for run yet.")
    except WorkspaceViolationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return WorkspaceFileContentResponse(
        run_id=run_id,
        path=norm,
        size=size,
        language=detect_language(norm),
        is_binary=is_binary,
        truncated=truncated,
        content=content,
    )


@api_router.get("/runs/{run_id}/diff", response_model=WorkspaceDiffResponse)
async def get_run_workspace_diff(run_id: str, request: Request) -> WorkspaceDiffResponse:
    st = _state(request)
    await _require_run_access(st, run_id, _current_user_id(request))
    orch_ws = st.orchestrator.get_run_workspace(run_id) if st.orchestrator is not None else None
    snapshot = await st.repo.get_workspace_snapshot(run_id)

    if orch_ws is not None and (orch_ws / ".git").exists():
        base_sha = snapshot.base_sha if snapshot else None
        git = HardenedGit()
        try:
            head_sha = await git.head_sha(orch_ws, "HEAD")
            raw_diff = (
                await git.diff(orch_ws, base_sha) if base_sha and base_sha != head_sha else ""
            )
            parsed = parse_unified_diff(raw_diff)
            diffs = [WorkspaceFileDiff.model_validate(item) for item in parsed]
            if diffs or not snapshot:
                return WorkspaceDiffResponse(
                    run_id=run_id,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    files=diffs,
                )
        except (GitError, WorkspaceViolationError):
            pass

    if snapshot is not None:
        return WorkspaceDiffResponse(
            run_id=run_id,
            base_sha=snapshot.base_sha,
            head_sha=snapshot.head_sha,
            files=[WorkspaceFileDiff.model_validate(item) for item in snapshot.diff_summary],
        )

    return WorkspaceDiffResponse(run_id=run_id)


@api_router.get("/runs/{run_id}/export.zip")
async def download_run_workspace_zip(run_id: str, request: Request) -> Response:
    st = _state(request)
    run = await _require_run_access(st, run_id, _current_user_id(request))
    orch_ws = st.orchestrator.get_run_workspace(run_id) if st.orchestrator is not None else None
    snapshot = await st.repo.get_workspace_snapshot(run_id)

    if orch_ws is not None and orch_ws.is_dir():
        zip_bytes = build_zip_from_dir(orch_ws)
    elif snapshot is not None:
        zip_bytes = build_zip_from_snapshot(snapshot)
    else:
        raise HTTPException(status_code=404, detail="No workspace files available to download.")

    if not zip_bytes:
        raise HTTPException(status_code=404, detail="Workspace contains no exportable files.")

    safe_slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", run.project_id or "foundry-app").strip("-")
    filename = f"{safe_slug or 'foundry-app'}-{run_id}.zip"
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@api_router.post("/runs/{run_id}/export/github", response_model=GitHubExportResponse)
async def export_run_workspace_to_github(
    run_id: str,
    body: GitHubExportRequest,
    request: Request,
) -> GitHubExportResponse:
    st = _state(request)
    user_id = _current_user_id(request)
    await _require_run_access(st, run_id, user_id)

    orch_ws = st.orchestrator.get_run_workspace(run_id) if st.orchestrator is not None else None
    snapshot = await st.repo.get_workspace_snapshot(run_id)
    if orch_ws is not None and orch_ws.is_dir():
        files = collect_files_from_dir(orch_ws)
    elif snapshot is not None:
        files = collect_files_from_snapshot(snapshot)
    else:
        raise HTTPException(status_code=404, detail="No workspace files available to export.")

    token = ""
    if body.token_key_var:
        try:
            norm_key = normalize_api_key_var_name(body.token_key_var)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        store = st.resolve_user_store()
        registry = await store.load_keys_registry(user_id)
        key_entry = next((k for k in registry.keys if k.name == norm_key), None)
        if key_entry is None:
            raise HTTPException(status_code=400, detail=f"Unknown API key variable '{norm_key}'")
        try:
            reader = await store.build_secret_reader(user_id)
            token = (reader.get_secret(key_entry.key_ref, allow_env_fallback=False) or "").strip()
        except VaultError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif body.github_token:
        token = body.github_token.strip()

    if not token:
        raise HTTPException(
            status_code=400,
            detail="Provide a GitHub personal access token or select a saved token variable.",
        )

    try:
        receipt = await push_workspace_to_github(
            files=files,
            owner=body.owner,
            repo=body.repo,
            token=token,
            branch=body.branch,
            commit_message=body.commit_message,
            create_repo=body.create_repo,
            private=body.private,
        )
    except SecretScanBlockedError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except GitHubExportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    await st.repo.emit_event(
        run_id=run_id,
        event_type="workspace.exported",
        subject_id=run_id,
        payload={
            "target": "github",
            "repo_url": receipt["repo_url"],
            "branch": receipt["branch"],
            "commit_sha": receipt["commit_sha"],
            "files_pushed": receipt["files_pushed"],
        },
    )
    await st.relay.flush_once()
    return GitHubExportResponse(run_id=run_id, **receipt)
