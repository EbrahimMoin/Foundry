"""Offline $0 unit tests for Existing-Repo (brownfield) inspection, branch isolation & routes."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from foundry.api import DaemonState, create_app
from foundry.blackboard import (
    EventDispatcher,
    EventRelay,
    InMemoryBlackboardRepository,
    TaskStatus,
)
from foundry.concurrency.merge_queue import SerialMergeQueue
from foundry.concurrency.reservations import WriteReservationManager
from foundry.decisions import DecisionService
from foundry.sandbox.repo_inspector import BROWNFIELD_IGNORED_DIRS, inspect_local_repo
from foundry.sandbox.semaphore import HeavyExecSemaphore
from foundry.security.hardened_git import HardenedGit
from foundry.security.workspace_guard import SymlinkViolationError


async def _init_sample_repo(repo_dir: Path) -> tuple[HardenedGit, str]:
    git = HardenedGit()
    await git.init_repo(repo_dir, initial_branch="main")
    (repo_dir / "backend").mkdir(parents=True)
    (repo_dir / "backend" / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["fastapi>=0.115"]\n',
        encoding="utf-8",
    )
    (repo_dir / "frontend").mkdir(parents=True)
    (repo_dir / "frontend" / "package.json").write_text(
        json.dumps({"name": "demo-ui", "dependencies": {"react": "^19.0.0"}}),
        encoding="utf-8",
    )
    (repo_dir / "contracts").mkdir(parents=True)
    (repo_dir / "contracts" / "openapi.yaml").write_text(
        "openapi: 3.1.0\ninfo:\n  title: demo\n  version: '1'\npaths: {}\n",
        encoding="utf-8",
    )
    sha = await git.commit(
        repo_dir,
        "chore: initial brownfield repo",
        ["backend/", "frontend/", "contracts/"],
    )
    return git, sha


async def test_inspect_local_repo_tolerates_node_modules_symlinks_but_blocks_source_symlinks(
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "sample_repo"
    git, base_sha = await _init_sample_repo(repo_dir)

    # Untracked symlink inside ignored node_modules/.bin/ should NOT fail inspection
    bin_dir = repo_dir / "frontend" / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    target_bin = repo_dir / "frontend" / "package.json"
    os.symlink(target_bin, bin_dir / "tool")

    info = await inspect_local_repo(repo_dir, git=git)
    assert info.is_git_repo is True
    assert info.current_branch == "main"
    assert info.head_sha == base_sha
    assert set(info.detected_stacks) >= {"python", "fastapi", "node", "react"}
    assert info.openapi_paths == ["contracts/openapi.yaml"]

    # Tracked/source symlink outside ignored dirs MUST still be rejected
    os.symlink(target_bin, repo_dir / "backend" / "evil_link")
    with pytest.raises(SymlinkViolationError):
        await inspect_local_repo(repo_dir, git=git)


async def test_brownfield_clone_and_serial_merge_queue_isolate_user_repo(tmp_path: Path) -> None:
    user_repo = tmp_path / "user_repo"
    git, orig_sha = await _init_sample_repo(user_repo)
    # Add an uncommitted file in the user's repo to prove Foundry never touches it
    dirty_file = user_repo / "notes.txt"
    dirty_file.write_text("user wip\n", encoding="utf-8")

    cloned_repo = tmp_path / "run_root" / "repo"
    run_branch = "foundry/run_brownfield"
    cloned_sha = await git.clone_local(
        user_repo,
        cloned_repo,
        branch_name=run_branch,
        ignored_dirs=BROWNFIELD_IGNORED_DIRS,
    )
    assert cloned_sha == orig_sha
    assert await git.current_branch(cloned_repo) == run_branch

    bb = InMemoryBlackboardRepository()
    run = await bb.create_run(project_id="user_repo", budget_usd=5.0)
    task = await bb.create_task(
        run_id=run.id,
        wave=2,
        domain="backend",
        feature="items",
        title="Add items router",
        description="Create items module",
        budget_implement_usd=0.5,
        budget_review_usd=0.1,
        write_set=["backend/items.py"],
        status=TaskStatus.VERIFIED,
    )
    wt_dir = tmp_path / "run_root" / "worktrees" / task.id
    ws_dir = tmp_path / "run_root" / "workspaces" / task.id
    task_branch = f"task/{task.id}"
    await git.create_worktree(cloned_repo, task_branch, run_branch, wt_dir)
    task = await bb.update_task_metadata(
        task.id,
        task.version,
        branch=task_branch,
        worktree_path=str(wt_dir),
    )
    (wt_dir / "backend" / "items.py").write_text("ITEMS = []\n", encoding="utf-8")
    await git.commit(wt_dir, "feat: add items", ["backend/items.py"])

    mq = SerialMergeQueue(
        bb,
        git,
        HeavyExecSemaphore(2),
        WriteReservationManager(bb),
        repo_dir=cloned_repo,
        worktrees_root=tmp_path / "run_root" / "worktrees",
        workspaces_root=tmp_path / "run_root" / "workspaces",
        target_branch=run_branch,
    )
    ws_dir.mkdir(parents=True, exist_ok=True)
    outcome = await mq.process_task(run.id, task.id)
    assert outcome.status == "merged"
    assert outcome.merged_sha is not None
    assert outcome.merged_sha != orig_sha
    assert run_branch in outcome.detail
    assert (cloned_repo / "backend" / "items.py").is_file()

    # Original user repo branch, HEAD SHA, and uncommitted WIP file remain untouched
    assert await git.current_branch(user_repo) == "main"
    assert await git.head_sha(user_repo, "main") == orig_sha
    assert not (user_repo / "backend" / "items.py").exists()
    assert dirty_file.read_text(encoding="utf-8") == "user wip\n"


async def test_brownfield_api_routes_local_and_cloud_blocks(tmp_path: Path) -> None:
    user_repo = tmp_path / "api_repo"
    await _init_sample_repo(user_repo)

    def _make_client(storage_mode: str) -> TestClient:
        bb = InMemoryBlackboardRepository()
        disp = EventDispatcher(bb)
        st = DaemonState(
            repo=bb,
            dispatcher=disp,
            relay=EventRelay(bb, disp),
            decisions=DecisionService(bb),
            config_dir=tmp_path / f"cfg_{storage_mode}",
            project_dir=tmp_path / f"proj_{storage_mode}",
            storage_mode=storage_mode,  # type: ignore[arg-type]
        )
        return TestClient(create_app(st))

    local_client = _make_client("local")
    insp = local_client.get("/api/repos/inspect", params={"path": str(user_repo)})
    assert insp.status_code == 200, insp.text
    assert insp.json()["name"] == "api_repo"
    assert "fastapi" in insp.json()["detected_stacks"]

    created = local_client.post(
        "/api/runs",
        json={
            "prompt": "Add rate limiting",
            "repo_mode": "existing_repo",
            "repo_path": str(user_repo),
            "auto_start": False,
        },
    )
    assert created.status_code == 200, created.text
    data = created.json()
    assert data["run"]["project_id"] == "api_repo"
    assert f"foundry/{data['run']['id']}" in data["messages"][-1]["body"]

    # Cloud Web mode strictly rejects local repo inspection & existing_repo runs
    cloud_client = _make_client("db")
    assert (
        cloud_client.get("/api/repos/inspect", params={"path": str(user_repo)}).status_code == 400
    )
    assert (
        cloud_client.post(
            "/api/runs",
            json={
                "prompt": "Nope",
                "repo_mode": "existing_repo",
                "repo_path": str(user_repo),
                "auto_start": False,
            },
        ).status_code
        == 400
    )
