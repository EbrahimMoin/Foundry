"""Offline $0 unit tests for ACP stdio client, permission guards, workers, and API routes."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from foundry.acp import (
    ACPImplementerWorker,
    ACPServerConfig,
    ACPVerifierWorker,
    StdioACPClient,
    evaluate_acp_permission,
    get_acp_server,
)
from foundry.acp.protocol import ACPPermissionRequest
from foundry.api import DaemonState, create_app
from foundry.blackboard import (
    EventDispatcher,
    EventRelay,
    InMemoryBlackboardRepository,
    TaskStatus,
)
from foundry.decisions import DecisionService
from foundry.sandbox.protocol import PackageInstallPolicy
from foundry.security.hardened_git import HardenedGit

_MOCK_ACP_SERVER_PY = r"""
import json, pathlib, sys

mode = sys.argv[1] if len(sys.argv) > 1 else "happy"
cwd = pathlib.Path(".")

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def req_perm(req_id, tool_name, kind, paths=None, command=None):
    tc = {"name": tool_name, "kind": kind, "rawInput": {}}
    if paths is not None:
        tc["locations"] = [{"path": p} for p in paths]
        tc["rawInput"]["paths"] = paths
    if command is not None:
        tc["rawInput"]["command"] = command
    send({
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "session/request_permission",
        "params": {
            "sessionId": "sess_mock_1",
            "toolCall": tc,
            "options": [
                {"optionId": "allow_once", "kind": "allow_once"},
                {"optionId": "reject_once", "kind": "reject_once"},
            ],
        },
    })
    resp = json.loads(sys.stdin.readline())
    return resp.get("result", {}).get("outcome", {}).get("optionId")

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "mock-acp", "version": "1.0.0"},
                "agentCapabilities": {},
            },
        })
    elif method == "session/new":
        cwd = pathlib.Path(msg["params"]["cwd"])
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess_mock_1"}})
    elif method == "session/prompt":
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess_mock_1",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Working on task..."},
                },
            },
        })
        if mode == "happy":
            ok_opt = req_perm("p1", "write_file", "edit", paths=["backend/app/hello.py"])
            deny_opt = req_perm("p2", "write_file", "edit", paths=["frontend/src/evil.tsx"])
            git_opt = req_perm("p3", "run_command", "execute", command="git status")
            pkg_opt = req_perm("p4", "run_command", "execute", command="pip install evilpkg")
            if ok_opt == "allow_once":
                target = cwd / "backend" / "app" / "hello.py"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('MSG = "hello"\n', encoding="utf-8")
            assert deny_opt == "reject_once"
            assert git_opt == "reject_once"
            assert pkg_opt == "reject_once"
        elif mode == "rogue":
            evil = cwd / "frontend" / "src" / "evil.tsx"
            evil.parent.mkdir(parents=True, exist_ok=True)
            evil.write_text("export const EVIL = true;\n", encoding="utf-8")
        elif mode == "verifier":
            opt = req_perm(
                "pv1", "write_file", "edit",
                paths=["backend/tests/blackbox/auth/test_ok.py"],
            )
            if opt == "allow_once":
                tf = cwd / "backend" / "tests" / "blackbox" / "auth" / "test_ok.py"
                tf.parent.mkdir(parents=True, exist_ok=True)
                tf.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
"""


def _write_mock_script(tmp_path: Path) -> Path:
    script = tmp_path / "mock_acp.py"
    script.write_text(_MOCK_ACP_SERVER_PY, encoding="utf-8")
    return script


def test_evaluate_acp_permission_guards(tmp_path: Path) -> None:
    policy = PackageInstallPolicy(curated_python_allowlist=frozenset({"httpx"}))
    opts = [
        {"optionId": "allow_once", "kind": "allow_once"},
        {"optionId": "reject_once", "kind": "reject_once"},
    ]
    ws = tmp_path / "ws"
    ws.mkdir()

    ok = evaluate_acp_permission(
        ACPPermissionRequest(
            request_id=1,
            session_id="s",
            tool_name="edit_file",
            kind="edit",
            paths=["backend/app/main.py"],
            options=opts,
        ),
        workspace_dir=ws,
        write_set=["backend/app/"],
        package_policy=policy,
    )
    assert ok.allowed is True and ok.option_id == "allow_once"

    outside = evaluate_acp_permission(
        ACPPermissionRequest(
            request_id=2,
            session_id="s",
            tool_name="edit_file",
            kind="edit",
            paths=["frontend/src/App.tsx"],
            options=opts,
        ),
        workspace_dir=ws,
        write_set=["backend/app/"],
        package_policy=policy,
    )
    assert outside.allowed is False and outside.option_id == "reject_once"

    git_meta = evaluate_acp_permission(
        ACPPermissionRequest(
            request_id=3,
            session_id="s",
            tool_name="edit_file",
            kind="edit",
            paths=[".git/config"],
            options=opts,
        ),
        workspace_dir=ws,
        write_set=[".git/"],
        package_policy=policy,
    )
    assert git_meta.allowed is False

    git_cmd = evaluate_acp_permission(
        ACPPermissionRequest(
            request_id=4,
            session_id="s",
            tool_name="shell",
            kind="execute",
            command="git commit -m nope",
            options=opts,
        ),
        workspace_dir=ws,
        write_set=["backend/app/"],
        package_policy=policy,
    )
    assert git_cmd.allowed is False

    bad_pkg = evaluate_acp_permission(
        ACPPermissionRequest(
            request_id=5,
            session_id="s",
            tool_name="shell",
            kind="execute",
            command="uv pip install untrusted-pkg",
            options=opts,
        ),
        workspace_dir=ws,
        write_set=["backend/app/"],
        package_policy=policy,
    )
    assert bad_pkg.allowed is False

    good_pkg = evaluate_acp_permission(
        ACPPermissionRequest(
            request_id=6,
            session_id="s",
            tool_name="shell",
            kind="execute",
            command="uv pip install httpx",
            options=opts,
        ),
        workspace_dir=ws,
        write_set=["backend/app/"],
        package_policy=policy,
    )
    assert good_pkg.allowed is True


async def test_acp_stdio_client_and_implementer_worker(tmp_path: Path) -> None:
    script = _write_mock_script(tmp_path)
    repo_dir = tmp_path / "repo"
    wt_dir = tmp_path / "wt"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()

    git = HardenedGit()
    await git.init_repo(repo_dir)
    (repo_dir / "README.md").write_text("init\n", encoding="utf-8")
    await git.commit(repo_dir, "init", ["README.md"])
    await git.create_worktree(repo_dir, "task/t1", "main", wt_dir)

    # Low-level client handshake test
    client = StdioACPClient([sys.executable, str(script), "happy"], cwd=ws_dir)
    await client.start()
    try:
        init_res = await client.initialize()
        assert init_res.protocol_version == 1
        assert init_res.server_name == "mock-acp"
        sid = await client.new_session(ws_dir)
        assert sid == "sess_mock_1"
    finally:
        await client.aclose()

    # Worker happy path with permission gating + event streaming
    bb = InMemoryBlackboardRepository()
    dispatcher = EventDispatcher(bb)
    relay = EventRelay(bb, dispatcher)
    run = await bb.create_run(project_id="acp-test", budget_usd=1.0)
    task = await bb.create_task(
        run_id=run.id,
        wave=2,
        domain="backend",
        feature="auth",
        title="Add hello module",
        description="Write backend/app/hello.py",
        budget_implement_usd=0.5,
        budget_review_usd=0.1,
        write_set=["backend/app/"],
        status=TaskStatus.IN_PROGRESS,
    )
    (ws_dir / "README.md").write_text("init\n", encoding="utf-8")
    cfg = ACPServerConfig(
        id="antigravity",
        label="Google Antigravity",
        command=[sys.executable, str(script), "happy"],
        family="google",
        description="mock",
        install_hint="none",
        auth_note="mock",
    )
    worker = ACPImplementerWorker(
        cfg,
        repo=bb,
        relay=relay,
        git=git,
        write_set=["backend/app/"],
    )
    out = await worker.run_task(task=task, workspace_dir=ws_dir, worktree_dir=wt_dir)
    assert out["status"] == "passed", out
    assert out["committed_sha"]
    assert len(out["denied_permissions"]) == 3
    assert (wt_dir / "backend" / "app" / "hello.py").is_file()
    events = await bb.list_events_after(0, run_id=run.id)
    ev_types = [e.type for e in events]
    assert "acp.update" in ev_types
    assert "acp.permission_denied" in ev_types

    # Worker rogue write bypass (writes outside write_set without requesting permission)
    rogue_ws = tmp_path / "rogue_ws"
    rogue_wt = tmp_path / "rogue_wt"
    rogue_ws.mkdir()
    (rogue_ws / "README.md").write_text("init\n", encoding="utf-8")
    await git.create_worktree(repo_dir, "task/t2", "main", rogue_wt)
    rogue_cfg = cfg.model_copy(update={"command": [sys.executable, str(script), "rogue"]})
    rogue_worker = ACPImplementerWorker(
        rogue_cfg,
        repo=bb,
        relay=relay,
        git=git,
        write_set=["backend/app/"],
    )
    rogue_out = await rogue_worker.run_task(
        task=task,
        workspace_dir=rogue_ws,
        worktree_dir=rogue_wt,
    )
    assert rogue_out["status"] == "failed"
    assert not (rogue_wt / "frontend" / "src" / "evil.tsx").exists()


async def test_acp_verifier_worker_enforces_cross_family(tmp_path: Path) -> None:
    script = _write_mock_script(tmp_path)
    repo_dir = tmp_path / "vrepo"
    wt_dir = tmp_path / "vwt"
    ws_dir = tmp_path / "vws"
    ws_dir.mkdir()
    (ws_dir / "README.md").write_text("init\n", encoding="utf-8")

    git = HardenedGit()
    await git.init_repo(repo_dir)
    (repo_dir / "README.md").write_text("init\n", encoding="utf-8")
    await git.commit(repo_dir, "init", ["README.md"])
    await git.create_worktree(repo_dir, "task/verif", "main", wt_dir)

    bb = InMemoryBlackboardRepository()
    relay = EventRelay(bb, EventDispatcher(bb))
    run = await bb.create_run(project_id="verif-test", budget_usd=1.0)
    task = await bb.create_task(
        run_id=run.id,
        wave=2,
        domain="backend",
        feature="auth",
        title="Verify auth",
        description="Write G3 tests",
        budget_implement_usd=0.5,
        budget_review_usd=0.1,
    )

    same_fam_cfg = ACPServerConfig(
        id="gemini_cli",
        label="Gemini CLI",
        command=[sys.executable, str(script), "verifier"],
        family="google",
        description="mock",
        install_hint="none",
        auth_note="mock",
    )
    same_worker = ACPVerifierWorker(
        same_fam_cfg,
        repo=bb,
        relay=relay,
        allowed_test_paths=["backend/tests/blackbox/auth/"],
        git=git,
        peer_implementer_family="google",
    )
    blocked = await same_worker.verify_task(
        task=task,
        workspace_dir=ws_dir,
        worktree_dir=wt_dir,
    )
    assert blocked.status == "escalated_orchestrator"
    assert "cross-family" in blocked.summary.lower()

    cross_cfg = same_fam_cfg.model_copy(update={"id": "claude_code_acp", "family": "anthropic"})
    cross_worker = ACPVerifierWorker(
        cross_cfg,
        repo=bb,
        relay=relay,
        allowed_test_paths=["backend/tests/blackbox/auth/"],
        git=git,
        peer_implementer_family="google",
    )
    passed = await cross_worker.verify_task(
        task=task,
        workspace_dir=ws_dir,
        worktree_dir=wt_dir,
    )
    assert passed.status == "verified"
    assert passed.committed_test_sha
    assert (wt_dir / "backend" / "tests" / "blackbox" / "auth" / "test_ok.py").is_file()


def test_acp_routes_and_cloud_mode_a7_2_blocks(tmp_path: Path) -> None:
    assert get_acp_server("antigravity") is not None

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

    # Local mode permits ACP listing & Layer 3 ACP binding; rejects Layer 1 ACP binding
    local_client = _make_client("local")
    res_list = local_client.get("/api/settings/acp")
    assert res_list.status_code == 200
    body = res_list.json()
    assert body["available_in_current_mode"] is True
    assert any(s["id"] == "antigravity" for s in body["servers"])

    res_l3 = local_client.post(
        "/api/settings/agents",
        json={
            "name": "AGY Worker",
            "layer": 3,
            "role": "implementer",
            "auth_source": "acp_agent",
            "acp_agent_id": "antigravity",
        },
    )
    assert res_l3.status_code == 200, res_l3.text
    created_slot = res_l3.json()["agents"][-1]
    assert created_slot["auth_source"] == "acp_agent"
    assert created_slot["acp_agent_id"] == "antigravity"

    res_l1 = local_client.post(
        "/api/settings/agents",
        json={
            "name": "Bad L1 ACP",
            "layer": 1,
            "role": "orchestrator",
            "auth_source": "acp_agent",
            "acp_agent_id": "antigravity",
        },
    )
    assert res_l1.status_code == 400

    # Cloud Web mode blocks ACP probe and ACP agent binding strictly (A7-2)
    cloud_client = _make_client("db")
    cloud_list = cloud_client.get("/api/settings/acp")
    assert cloud_list.status_code == 200
    assert cloud_list.json()["available_in_current_mode"] is False
    assert cloud_client.post("/api/settings/acp/antigravity/probe").status_code == 400
    cloud_bind = cloud_client.post(
        "/api/settings/agents",
        json={
            "name": "Blocked Cloud ACP",
            "layer": 3,
            "role": "implementer",
            "auth_source": "acp_agent",
            "acp_agent_id": "antigravity",
        },
    )
    assert cloud_bind.status_code == 400
    assert json.loads(cloud_bind.text)["detail"]
