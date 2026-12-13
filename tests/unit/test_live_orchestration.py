"""Offline $0 end-to-end tests for Slice W4: live RunSupervisor orchestration & Cloud A7-2."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from foundry.api import DaemonState, create_app
from foundry.api.auth import AuthUser
from foundry.api.orchestrator import RunOrchestrationService, apply_roster_to_models
from foundry.api.server import create_cloud_app
from foundry.api.user_store import DatabaseUserStore
from foundry.blackboard import EventDispatcher, EventRelay, InMemoryBlackboardRepository
from foundry.config import (
    AgentRosterConfig,
    AgentSlotConfig,
    ApiKeyEntry,
    ApiKeysRegistryConfig,
    default_models_config,
)
from foundry.decisions import DecisionService
from foundry.gateway import CassetteStore, MissPolicy
from foundry.security.vault import ServerSecretCipher


class _HeaderAuth:
    async def verify_token(self, token: str) -> AuthUser:
        return AuthUser(user_id=token.strip(), auth_mode="clerk")


def _build_orchestrated_app(
    *,
    cassettes: CassetteStore | None = None,
    storage_mode: str = "db",
) -> tuple[Any, DaemonState, InMemoryBlackboardRepository]:
    repo = InMemoryBlackboardRepository()
    dispatcher = EventDispatcher(repo)
    relay = EventRelay(repo, dispatcher)
    decisions = DecisionService(repo)
    cipher = ServerSecretCipher(master_key="w4-test-master-key-32-characters!!")
    user_store = (
        DatabaseUserStore(repo=repo, cipher=cipher, default_project_name="s1_bookmarks")
        if storage_mode == "db"
        else None
    )

    state = DaemonState(
        repo=repo,
        dispatcher=dispatcher,
        relay=relay,
        decisions=decisions,
        storage_mode="db" if storage_mode == "db" else "local",
        user_store=user_store,
        auth_mode="clerk" if storage_mode == "db" else "local",
        auth_provider=_HeaderAuth() if storage_mode == "db" else None,
        start_relay_in_lifespan=True,
    )
    state.orchestrator = RunOrchestrationService(
        state,
        cassettes=cassettes,
        max_concurrent_runs=4,
    )
    return create_app(state), state, repo


def _wait_until(
    client: TestClient,
    run_id: str,
    headers: dict[str, str],
    predicate: Any,
    *,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_payload: dict[str, Any] = {}
    while time.monotonic() < deadline:
        res = client.get(f"/api/runs/{run_id}", headers=headers)
        assert res.status_code == 200
        last_payload = res.json()
        if predicate(last_payload):
            return last_payload
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting on run {run_id}; last state={last_payload}")


def test_live_orchestration_create_decision_resume_to_wave2_complete() -> None:
    spec_text = Path("bench/specs/s1_bookmarks/spec.md").read_text(encoding="utf-8")
    cassettes = CassetteStore(Path("tests/cassettes"), miss_policy=MissPolicy.STRICT)
    app, _state, _repo = _build_orchestrated_app(cassettes=cassettes, storage_mode="db")

    with TestClient(app) as client:
        alice = {"Authorization": "Bearer user_alice"}
        created = client.post(
            "/api/runs",
            json={
                "prompt": spec_text,
                "project_id": "s1_bookmarks",
                "autonomy_preset": "balanced",
                "auto_start": True,
                "execution_mode": "plan_only",
            },
            headers=alice,
        )
        assert created.status_code == 200, created.text
        c_body = created.json()
        assert c_body["orchestration_started"] is True
        run_id = c_body["run"]["id"]

        # Wait for decision #1 (approve_requirements) and decision #2 (approve_architecture)
        for _ in range(2):
            _wait_until(
                client,
                run_id,
                alice,
                lambda r: r["phase"] in {"waiting_decision", "done"},
            )
            decs = client.get(f"/api/runs/{run_id}/decisions?status=pending", headers=alice).json()
            if not decs:
                break
            resolved = client.post(
                f"/api/decisions/{decs[0]['id']}/resolve",
                json={"action": "approve", "choice": "approve"},
                headers=alice,
            )
            assert resolved.status_code == 200, resolved.text

        final_run = _wait_until(client, run_id, alice, lambda r: r["phase"] == "done")
        assert final_run["phase"] == "done"

        contracts = client.get(f"/api/runs/{run_id}/contracts", headers=alice).json()
        assert len(contracts) == 4
        assert all(c["status"] == "locked" for c in contracts)

        tasks = client.get(f"/api/runs/{run_id}/tasks", headers=alice).json()
        assert len([t for t in tasks if t["wave"] == 1]) == 4
        assert len([t for t in tasks if t["wave"] == 2]) >= 4
        assert all(t["status"] == "MERGED" for t in tasks)

        msgs = client.get(f"/api/runs/{run_id}/messages", headers=alice).json()
        assert any("Build complete" in m["body"] for m in msgs)


def test_live_orchestration_missing_key_pauses_gracefully_and_roster_binding() -> None:
    base_models = default_models_config()
    roster = AgentRosterConfig(
        agents=[
            AgentSlotConfig(
                id="slot_orch",
                name="Lead Architect",
                layer=1,
                role="orchestrator",
                auth_source="api_key",
                api_key_var="API_KEY_1",
                model_name="gemini-2.5-pro",
                enabled=True,
            ),
            AgentSlotConfig(
                id="slot_rev",
                name="Sub Reviewer",
                layer=3,
                role="reviewer",
                auth_source="openai_subscription",
                model_name="gpt-5",
                enabled=True,
            ),
        ]
    )
    registry = ApiKeysRegistryConfig(
        keys=[
            ApiKeyEntry(
                name="API_KEY_1",
                provider="gemini",
                key_ref="vault:api_key_1",
                masked_preview="AIza...1234",
                backend="cloud_encrypted",
            )
        ]
    )

    cloud_models = apply_roster_to_models(base_models, roster, registry, cloud_mode=True)
    orch_profile = cloud_models.assignments.roles["orchestrator"]
    assert cloud_models.profiles[orch_profile].model == "gemini-2.5-pro"
    assert (
        cloud_models.providers[cloud_models.profiles[orch_profile].provider].key_ref
        == "vault:api_key_1"
    )
    assert cloud_models.policies.allow_openai_subscription_cli is False
    assert "@slot_reviewer" not in cloud_models.profiles

    # Running live orchestration without saved keys or cassettes pauses gracefully with notice
    app, _state, _repo = _build_orchestrated_app(cassettes=None, storage_mode="db")
    with TestClient(app) as client:
        alice = {"Authorization": "Bearer user_nokey"}
        created = client.post(
            "/api/runs",
            json={
                "prompt": "Build an invoice tracker",
                "project_id": "invoices",
                "autonomy_preset": "autopilot",
                "auto_start": True,
                "execution_mode": "plan_only",
            },
            headers=alice,
        )
        assert created.status_code == 200
        run_id = created.json()["run"]["id"]

        paused = _wait_until(client, run_id, alice, lambda r: r["phase"] in {"paused", "failed"})
        assert paused["phase"] == "paused"
        msgs = client.get(f"/api/runs/{run_id}/messages", headers=alice).json()
        assert any("Orchestration paused:" in m["body"] for m in msgs)


def test_live_orchestration_stop_cancels_and_cloud_blocks_openai_subscription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, state, _repo = _build_orchestrated_app(cassettes=None, storage_mode="db")

    # Inject a slow background task to verify POST /api/runs/{id}/stop cancels cleanly
    with TestClient(app) as client:
        alice = {"Authorization": "Bearer user_alice"}

        # Cloud A7-2 guard on OpenAI Subscription endpoints
        sub_get = client.get("/api/settings/subscriptions/openai", headers=alice)
        assert sub_get.status_code == 200
        assert sub_get.json()["available_in_current_mode"] is False
        assert sub_get.json()["cli_installed"] is False

        sub_put = client.put(
            "/api/settings/subscriptions/openai",
            json={"enabled": True},
            headers=alice,
        )
        assert sub_put.status_code == 400

        sub_test = client.post(
            "/api/settings/test-connection",
            json={"auth_source": "openai_subscription", "model": "gpt-5"},
            headers=alice,
        )
        assert sub_test.status_code == 400

        # Slow orchestrator task canceled by POST /api/runs/{id}/stop
        created = client.post(
            "/api/runs",
            json={
                "prompt": "Slow build",
                "project_id": "slow_proj",
                "auto_start": False,
            },
            headers=alice,
        )
        assert created.status_code == 200
        run_id = created.json()["run"]["id"]

        async def _slow_lifecycle(_run_id: str, *, mode: str) -> None:
            _ = mode
            await asyncio.sleep(10)

        assert state.orchestrator is not None
        monkeypatch.setattr(state.orchestrator, "_execute_lifecycle", _slow_lifecycle)

        started = client.post(f"/api/runs/{run_id}/start", headers=alice)
        assert started.status_code == 200
        assert state.orchestrator.is_running(run_id) is True

        stopped = client.post(f"/api/runs/{run_id}/stop", headers=alice)
        assert stopped.status_code == 200
        assert stopped.json()["phase"] == "stopped"
        assert state.orchestrator.is_running(run_id) is False

    # create_cloud_app() wires orchestrator + checkpoint_dsn without import-time side effects
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://u:p@ep-test-pooler.aws.neon.tech/db?sslmode=require"
    )
    monkeypatch.setenv(
        "DATABASE_URL_UNPOOLED", "postgresql://u:p@ep-test.aws.neon.tech/db?sslmode=require"
    )
    monkeypatch.setenv("FOUNDRY_MASTER_KEY", "w4-cloud-factory-master-key-32ch")
    monkeypatch.setenv("CLERK_ISSUER", "https://example.clerk.accounts.dev")
    cloud_app = create_cloud_app()
    assert cloud_app.state.daemon.orchestrator is not None
    assert "ep-test.aws.neon.tech" in str(cloud_app.state.daemon.checkpoint_dsn)
