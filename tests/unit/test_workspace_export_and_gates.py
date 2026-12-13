"""Offline $0 unit & integration tests for Slice W5 (Snapshots, Export, G3/G4/G5, SQLite DB)."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from foundry.api import DaemonState, create_app
from foundry.api.auth import AuthUser
from foundry.api.github_export import push_workspace_to_github
from foundry.api.orchestrator import RunOrchestrationService
from foundry.api.user_store import DatabaseUserStore
from foundry.api.workspace_export import build_workspace_snapshot_payload
from foundry.blackboard import EventDispatcher, EventRelay, InMemoryBlackboardRepository, TaskStatus
from foundry.config import BillingMode, BudgetConfig, TransportKind, default_models_config
from foundry.decisions import DecisionService
from foundry.gateway.protocol import GatewayRequest, GatewayResponse, ToolCallSpec
from foundry.sandbox.protocol import ExecPriority, ExecResult, PackageInstallPolicy, Sandbox
from foundry.security.hardened_git import HardenedGit
from foundry.security.vault import ServerSecretCipher
from foundry.stack_packs import FastAPIReactPostgresPack


class _HeaderAuth:
    async def verify_token(self, token: str) -> AuthUser:
        return AuthUser(user_id=token.strip(), auth_mode="clerk")


class _FakePreviewSandboxProvider:
    def __init__(self) -> None:
        self.created_envs: list[dict[str, str]] = []
        self.synced_files: list[str] = []
        self.tunnels_by_id: dict[str, dict[int, str]] = {}

    async def create(
        self,
        task_id: str,
        image: str,
        workspace_dir: Path,
        env: dict[str, str],
        **kwargs: Any,
    ) -> Sandbox:
        _ = (image, kwargs)
        self.created_envs.append(dict(env))
        self.synced_files = await asyncio.to_thread(
            lambda: sorted(
                p.relative_to(workspace_dir).as_posix()
                for p in workspace_dir.rglob("*")
                if p.is_file()
            )
        )
        cid = f"modal_prev_{task_id}"
        self.tunnels_by_id[cid] = {5173: f"https://{cid}-5173.modal.host"}
        return Sandbox(
            task_id=task_id,
            container_id=cid,
            workspace_dir=workspace_dir,
            image="modal-test",
            provider="modal",
            preview_urls=dict(self.tunnels_by_id[cid]),
        )

    async def exec(
        self,
        sandbox: Sandbox,
        cmd: list[str],
        *,
        network: bool = False,
        heavy: bool = False,
        priority: ExecPriority = ExecPriority.IMPLEMENT_G1_G2,
        timeout_s: int = 120,
    ) -> ExecResult:
        _ = (sandbox, cmd, network, heavy, priority, timeout_s)
        return ExecResult(exit_code=0, stdout="ok")

    async def install_package(
        self,
        sandbox: Sandbox,
        ecosystem: str,
        package_spec: str,
        policy: PackageInstallPolicy,
    ) -> ExecResult:
        _ = (sandbox, ecosystem, package_spec, policy)
        return ExecResult(exit_code=0, stdout="ok")

    async def start_preview_server(
        self,
        sandbox: Sandbox,
        cmd: list[str],
        *,
        port: int = 5173,
    ) -> tuple[int, str]:
        _ = cmd
        return port, self.tunnels_by_id[sandbox.container_id][port]

    async def get_preview_urls(
        self,
        sandbox: Sandbox,
        *,
        ports: list[int] | None = None,
    ) -> dict[int, str]:
        _ = ports
        return dict(self.tunnels_by_id.get(sandbox.container_id, {}))

    async def destroy(self, sandbox: Sandbox) -> None:
        self.tunnels_by_id.pop(sandbox.container_id, None)


def _make_cloud_app(
    *,
    sandbox_provider: Any = None,
) -> tuple[Any, DaemonState, InMemoryBlackboardRepository]:
    repo = InMemoryBlackboardRepository()
    dispatcher = EventDispatcher(repo)
    relay = EventRelay(repo, dispatcher)
    decisions = DecisionService(repo)
    cipher = ServerSecretCipher(master_key="w5-test-master-key-32-characters!!")
    user_store = DatabaseUserStore(repo=repo, cipher=cipher, default_project_name="notes_app")
    state = DaemonState(
        repo=repo,
        dispatcher=dispatcher,
        relay=relay,
        decisions=decisions,
        storage_mode="db",
        user_store=user_store,
        auth_mode="clerk",
        auth_provider=_HeaderAuth(),
        sandbox_provider=sandbox_provider,
        sandbox_provider_name="modal" if sandbox_provider else "unconfigured",
        start_relay_in_lifespan=True,
    )
    state.orchestrator = RunOrchestrationService(state, max_concurrent_runs=4)
    return create_app(state), state, repo


@pytest.mark.asyncio
async def test_workspace_snapshot_survives_temp_cleanup_and_preview_hydration(
    tmp_path: Path,
) -> None:
    preview_provider = _FakePreviewSandboxProvider()
    app, state, repo = _make_cloud_app(sandbox_provider=preview_provider)

    # Seed git repo with Wave 0 + generated feature file, save snapshot, then remove live temp repo
    repo_dir = tmp_path / "ephemeral_run_repo"
    git = HardenedGit()
    await git.init_repo(repo_dir)
    FastAPIReactPostgresPack().scaffold(repo_dir, app_name="NotesApp")
    base_sha = await git.commit(
        repo_dir,
        "chore: wave0",
        ["backend/", "frontend/", "contracts/", "infra/", "e2e/", ".spectral.yaml", ".github/"],
        allow_infra=True,
    )
    feat_file = repo_dir / "backend/app/features/notes/router.py"
    feat_file.parent.mkdir(parents=True, exist_ok=True)
    feat_file.write_text(
        '"""Notes router."""\nfrom fastapi import APIRouter\n\nrouter = APIRouter()\n',
        encoding="utf-8",
    )
    await git.commit(repo_dir, "feat(notes): add router", ["backend/app/features/notes/"])

    run = await repo.create_run(
        project_id="notes_app",
        budget_usd=5.0,
        owner_user_id="user_alice",
        phase="done",
    )
    archive_gzip, manifest, diff_summary, head_sha = await build_workspace_snapshot_payload(
        repo_dir,
        base_sha=base_sha,
        git=git,
    )
    await repo.save_workspace_snapshot(
        run_id=run.id,
        archive_gzip=archive_gzip,
        manifest=manifest,
        diff_summary=diff_summary,
        base_sha=base_sha,
        head_sha=head_sha,
    )
    # No entry in state.orchestrator._run_workspaces -> simulates wiped Render ephemeral disk

    with TestClient(app) as client:
        alice = {"Authorization": "Bearer user_alice"}
        bob = {"Authorization": "Bearer user_bob"}

        files_res = client.get(f"/api/runs/{run.id}/files", headers=alice)
        assert files_res.status_code == 200, files_res.text
        files_body = files_res.json()
        assert files_body["source"] == "snapshot"
        assert files_body["head_sha"] == head_sha
        paths = [f["path"] for f in files_body["files"]]
        assert "backend/app/features/notes/router.py" in paths

        content_res = client.get(
            f"/api/runs/{run.id}/files/content",
            params={"path": "backend/app/features/notes/router.py"},
            headers=alice,
        )
        assert content_res.status_code == 200
        assert content_res.json()["language"] == "python"
        assert "APIRouter" in content_res.json()["content"]

        # Reject path traversal and .git internals
        assert (
            client.get(
                f"/api/runs/{run.id}/files/content",
                params={"path": "../../etc/passwd"},
                headers=alice,
            ).status_code
            == 400
        )
        assert (
            client.get(
                f"/api/runs/{run.id}/files/content",
                params={"path": ".git/config"},
                headers=alice,
            ).status_code
            == 400
        )

        diff_res = client.get(f"/api/runs/{run.id}/diff", headers=alice)
        assert diff_res.status_code == 200
        diff_paths = [d["path"] for d in diff_res.json()["files"]]
        assert "backend/app/features/notes/router.py" in diff_paths

        zip_res = client.get(f"/api/runs/{run.id}/export.zip", headers=alice)
        assert zip_res.status_code == 200
        assert zip_res.headers["content-type"].startswith("application/zip")
        with zipfile.ZipFile(io.BytesIO(zip_res.content), "r") as zf:
            names = set(zf.namelist())
            assert "backend/app/features/notes/router.py" in names
            assert not any(n.startswith(".git/") or n == ".git" for n in names)

        # Hydrate persisted snapshot into preview sandbox with ephemeral SQLite DB env vars
        prev_res = client.post(
            f"/api/preview/{run.id}/sandbox",
            json={"port": 5173, "target": "frontend"},
            headers=alice,
        )
        assert prev_res.status_code == 200, prev_res.text
        assert prev_res.json()["available"] is True
        assert "backend/app/features/notes/router.py" in preview_provider.synced_files
        assert preview_provider.created_envs[-1]["DATABASE_URL"].startswith("sqlite+aiosqlite://")
        assert preview_provider.created_envs[-1]["TEST_DATABASE_URL"].startswith(
            "sqlite+aiosqlite://"
        )

        # Strict tenant isolation -> Bob gets 404
        assert client.get(f"/api/runs/{run.id}/files", headers=bob).status_code == 404
        assert client.get(f"/api/runs/{run.id}/export.zip", headers=bob).status_code == 404


@pytest.mark.asyncio
async def test_github_export_pushes_tree_and_blocks_secret_leaks(tmp_path: Path) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        path = request.url.path
        calls.append((request.method, path, body))
        if request.method == "GET" and path == "/repos/octo/my-app":
            return httpx.Response(404, json={"message": "Not Found"})
        if request.method == "GET" and path == "/user":
            return httpx.Response(200, json={"login": "octo"})
        if request.method == "POST" and path == "/user/repos":
            return httpx.Response(201, json={"default_branch": "main"})
        if request.method == "GET" and path == "/repos/octo/my-app/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "parent_sha_0"}})
        if request.method == "POST" and path == "/repos/octo/my-app/git/blobs":
            return httpx.Response(201, json={"sha": f"blob_{len(calls)}"})
        if request.method == "POST" and path == "/repos/octo/my-app/git/trees":
            return httpx.Response(201, json={"sha": "tree_sha_1"})
        if request.method == "POST" and path == "/repos/octo/my-app/git/commits":
            return httpx.Response(201, json={"sha": "commit_sha_2"})
        if request.method == "PATCH" and path == "/repos/octo/my-app/git/refs/heads/main":
            return httpx.Response(200, json={"ref": "refs/heads/main"})
        return httpx.Response(500, json={"message": f"Unexpected call {request.method} {path}"})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(base_url="https://api.github.com", transport=transport) as gh:
        receipt = await push_workspace_to_github(
            files={
                "README.md": b"# Foundry App\n",
                "backend/app/main.py": b"print('ok')\n",
            },
            owner="octo",
            repo="my-app",
            token="ghp_test_local_fixture_token",
            branch="main",
            create_repo=True,
            private=True,
            client=gh,
        )

    assert receipt["repo_url"] == "https://github.com/octo/my-app"
    assert receipt["commit_sha"] == "commit_sha_2"
    assert receipt["files_pushed"] == 2
    assert any(c[0] == "POST" and c[1] == "/user/repos" for c in calls)
    assert any(c[0] == "POST" and c[1] == "/repos/octo/my-app/git/trees" for c in calls)

    # End-to-end API SecretScanner block -> returns 422 before touching GitHub
    app, _state, repo = _make_cloud_app()
    ws_dir = tmp_path / "secret_ws"
    ws_dir.mkdir(parents=True)
    leaked_secret = "AKIA" + "IOSFODNN7EXAMPLE"
    (ws_dir / "config.py").write_text(f'AWS_KEY = "{leaked_secret}"\n', encoding="utf-8")
    archive_gzip, manifest, diff_summary, _ = await build_workspace_snapshot_payload(ws_dir)
    run = await repo.create_run(
        project_id="secret_test",
        budget_usd=2.0,
        owner_user_id="user_alice",
        phase="done",
    )
    await repo.save_workspace_snapshot(
        run_id=run.id,
        archive_gzip=archive_gzip,
        manifest=manifest,
        diff_summary=diff_summary,
    )

    with TestClient(app) as client:
        resp = client.post(
            f"/api/runs/{run.id}/export/github",
            json={
                "owner": "octo",
                "repo": "leaked-repo",
                "branch": "main",
                "github_token": "test_pat_123",
            },
            headers={"Authorization": "Bearer user_alice"},
        )
        assert resp.status_code == 422, resp.text
        assert "Blocked GitHub push" in resp.json()["detail"]
        assert leaked_secret not in resp.text


class _FakeBuildSandboxProvider:
    def __init__(self) -> None:
        self.exec_calls: list[list[str]] = []

    async def create(
        self,
        task_id: str,
        image: str,
        workspace_dir: Path,
        env: dict[str, str],
        **kwargs: Any,
    ) -> Sandbox:
        _ = (image, env, kwargs)
        return Sandbox(
            task_id=task_id,
            container_id=f"fake_{task_id}",
            workspace_dir=workspace_dir,
            image="fake-img",
            provider="modal",
        )

    async def exec(
        self,
        sandbox: Sandbox,
        cmd: list[str],
        *,
        network: bool = False,
        heavy: bool = False,
        priority: ExecPriority = ExecPriority.IMPLEMENT_G1_G2,
        timeout_s: int = 120,
    ) -> ExecResult:
        _ = (network, heavy, priority, timeout_s)
        self.exec_calls.append(list(cmd))
        joined = " ".join(cmd)
        if ".foundry_tmp/openapi.json" in joined:
            out_path = sandbox.workspace_dir / ".foundry_tmp/openapi.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(
                    {
                        "openapi": "3.1.0",
                        "info": {"title": "NotesApp", "version": "0.1.0"},
                        "paths": {
                            "/api/health": {"get": {"responses": {"200": {"description": "ok"}}}}
                        },
                    }
                ),
                encoding="utf-8",
            )
        return ExecResult(exit_code=0, stdout="passed")

    async def install_package(
        self,
        sandbox: Sandbox,
        ecosystem: str,
        package_spec: str,
        policy: PackageInstallPolicy,
    ) -> ExecResult:
        _ = (sandbox, ecosystem, package_spec, policy)
        return ExecResult(exit_code=0, stdout="ok")

    async def destroy(self, sandbox: Sandbox) -> None:
        _ = sandbox


class _ScriptedGateway:
    def __init__(self) -> None:
        self.impl_step = 0
        self.g3_step = 0
        self.g4_calls = 0

    async def complete(self, request: GatewayRequest) -> GatewayResponse:
        if request.role == "implementer":
            self.impl_step += 1
            if self.impl_step == 1:
                tool_calls = [
                    ToolCallSpec(
                        id="tc_write_auth",
                        name="write_file",
                        args={
                            "path": "backend/app/features/notes/auth_guard.py",
                            "content": (
                                '"""Notes auth helper."""\n\n'
                                "def check_access(role: str) -> bool:\n"
                                '    return role in {"admin", "member"}\n'
                            ),
                        },
                    )
                ]
            else:
                tool_calls = [
                    ToolCallSpec(
                        id="tc_finish",
                        name="finish_build",
                        args={"summary": "Implemented notes auth guard"},
                    )
                ]
            return GatewayResponse(
                provider_id="gemini_paid",
                model="gemini-2.5-flash",
                transport=TransportKind.GOOGLE_GENAI,
                billing_mode=BillingMode.PAID_API,
                tool_calls=tool_calls,
                family="gemini",
            )

        if request.role == "test_writer":
            self.g3_step += 1
            if self.g3_step == 1:
                tool_calls = [
                    ToolCallSpec(
                        id="g3_write",
                        name="write_test_file",
                        args={
                            "path": "backend/tests/blackbox/notes/test_notes_bb.py",
                            "content": "def test_notes_smoke() -> None:\n    assert True\n",
                        },
                    )
                ]
            elif self.g3_step == 2:
                tool_calls = [ToolCallSpec(id="g3_run", name="run_g3_tests", args={})]
            else:
                tool_calls = [
                    ToolCallSpec(
                        id="g3_done",
                        name="finish_tests",
                        args={"summary": "Black-box notes tests passed"},
                    )
                ]
            return GatewayResponse(
                provider_id="xai_paid",
                model="grok-3-mini",
                transport=TransportKind.OPENAI_COMPAT,
                billing_mode=BillingMode.PAID_API,
                tool_calls=tool_calls,
                family="xai",
            )

        if request.role == "reviewer":
            self.g4_calls += 1
            return GatewayResponse(
                provider_id="xai_paid",
                model="grok-3-mini",
                transport=TransportKind.OPENAI_COMPAT,
                billing_mode=BillingMode.PAID_API,
                content=json.dumps(
                    {
                        "approved": True,
                        "summary": "Auth helper looks clean.",
                        "findings": [],
                    }
                ),
                family="xai",
            )

        raise AssertionError(f"Unexpected role requested in test: {request.role}")

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_live_orchestration_wires_g3_g4_g5_and_persists_snapshot() -> None:
    fake_sbx = _FakeBuildSandboxProvider()
    _, state, repo = _make_cloud_app(sandbox_provider=fake_sbx)
    assert state.orchestrator is not None

    run = await repo.create_run(
        project_id="notes_app",
        budget_usd=5.0,
        owner_user_id="user_alice",
        phase="wave2",
    )
    await repo.save_contract_version(
        run_id=run.id,
        name="api",
        domain="backend",
        kind="openapi",
        body={"openapi": "3.1.0", "paths": {"/api/health": {"get": {}}}},
    )
    await repo.upsert_feature(run.id, "notes", status="pending", budget_blackbox_tests_usd=0.5)
    task = await repo.create_task(
        run_id=run.id,
        wave=2,
        domain="backend",
        feature="notes",
        kind="build",
        title="Add notes auth guard",
        description="Add role check helper for notes feature.",
        status=TaskStatus.READY,
        write_set=["backend/app/features/notes/"],
        budget_implement_usd=0.5,
        budget_review_usd=0.2,
    )

    models_cfg = default_models_config()
    gateway = _ScriptedGateway()
    try:
        scheduler = await state.orchestrator._build_sandbox_scheduler(
            run=run,
            sandbox_provider=fake_sbx,
            gateway=gateway,  # type: ignore[arg-type]
            models_cfg=models_cfg,
            budget_cfg=BudgetConfig(),
        )
        outcomes = await asyncio.wait_for(scheduler.run_wave(run.id, wave=2), timeout=15.0)
        assert len(outcomes) == 1
        assert outcomes[0].status == "merged"

        final_task = await repo.get_task(task.id)
        assert final_task.status == TaskStatus.MERGED
        assert final_task.worktree_path is not None
        assert gateway.g4_calls == 1

        events = await repo.list_events_after(0, run_id=run.id)
        ev_types = {e.type for e in events}
        assert "gate.g3_completed" in ev_types
        assert "gate.g4_completed" in ev_types
        assert "gate.g5_completed" in ev_types
        assert "workspace.snapshot_saved" in ev_types

        snap = await repo.get_workspace_snapshot(run.id)
        assert snap is not None
        snap_paths = [m["path"] for m in snap.manifest]
        assert "backend/app/features/notes/auth_guard.py" in snap_paths
        assert "backend/tests/blackbox/notes/test_notes_bb.py" in snap_paths
    finally:
        await state.orchestrator.shutdown()


def test_scaffolded_backend_passes_pytest_with_ephemeral_sqlite(tmp_path: Path) -> None:
    app_dir = tmp_path / "scaffolded_app"
    FastAPIReactPostgresPack().scaffold(app_dir, app_name="NotesApp")

    (app_dir / "backend/app/models/item.py").write_text(
        "from sqlalchemy import String\n"
        "from sqlalchemy.orm import Mapped, mapped_column\n"
        "from app.models.base import Base\n\n"
        "class Item(Base):\n"
        '    __tablename__ = "items"\n'
        "    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)\n"
        "    title: Mapped[str] = mapped_column(String(120))\n",
        encoding="utf-8",
    )
    router_dir = app_dir / "backend/app/features/items"
    router_dir.mkdir(parents=True, exist_ok=True)
    (router_dir / "__init__.py").write_text("", encoding="utf-8")
    (router_dir / "router.py").write_text(
        "from typing import Annotated\n"
        "from fastapi import APIRouter, Depends\n"
        "from pydantic import BaseModel\n"
        "from sqlalchemy import select\n"
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from app.core.db import get_db\n"
        "from app.models.item import Item\n\n"
        'router = APIRouter(prefix="/items")\n\n'
        "class ItemIn(BaseModel):\n"
        "    title: str\n\n"
        '@router.post("")\n'
        "async def create_item(\n"
        "    body: ItemIn,\n"
        "    db: Annotated[AsyncSession, Depends(get_db)],\n"
        ") -> dict[str, object]:\n"
        "    item = Item(title=body.title)\n"
        "    db.add(item)\n"
        "    await db.commit()\n"
        "    await db.refresh(item)\n"
        '    return {"id": item.id, "title": item.title}\n\n'
        '@router.get("")\n'
        "async def list_items(\n"
        "    db: Annotated[AsyncSession, Depends(get_db)],\n"
        ") -> list[dict[str, object]]:\n"
        "    rows = (await db.scalars(select(Item))).all()\n"
        '    return [{"id": r.id, "title": r.title} for r in rows]\n',
        encoding="utf-8",
    )
    (app_dir / "backend/tests/test_items_sqlite.py").write_text(
        "from typing import Any\n\n"
        "async def test_items_crud_over_ephemeral_sqlite(client: Any) -> None:\n"
        '    health = await client.get("/api/health")\n'
        "    assert health.status_code == 200\n"
        '    created = await client.post("/api/items", json={"title": "first note"})\n'
        "    assert created.status_code == 200\n"
        '    listed = await client.get("/api/items")\n'
        "    assert listed.status_code == 200\n"
        '    assert listed.json()[0]["title"] == "first note"\n',
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-o",
            "asyncio_mode=auto",
            "backend/tests",
        ],
        cwd=app_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
