"""Offline $0 unit tests for Slice W2: Clerk RS256 JWKS auth, isolation, & cloud app."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import jwt
import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from foundry.api import DaemonState, create_app
from foundry.api.auth import AuthError, ClerkJwtAuthProvider
from foundry.api.server import create_cloud_app
from foundry.api.user_store import DatabaseUserStore
from foundry.blackboard import EventDispatcher, EventRelay, InMemoryBlackboardRepository
from foundry.decisions import DecisionService
from foundry.security.vault import ServerSecretCipher


def _make_rsa_pair(kid: str) -> tuple[rsa.RSAPrivateKey, dict[str, Any]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "RS256"
    return private_key, jwk


def _sign_token(
    private_key: rsa.RSAPrivateKey,
    *,
    kid: str,
    sub: str,
    issuer: str = "https://clerk.example.dev",
    exp_offset_s: int = 300,
    email: str | None = None,
    name: str | None = None,
) -> str:
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": sub,
        "iss": issuer,
        "iat": now - 5,
        "exp": now + exp_offset_s,
    }
    if email:
        payload["email"] = email
    if name:
        payload["name"] = name
    return jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": kid})


@pytest.mark.asyncio
async def test_clerk_jwt_provider_verifies_rejects_and_rotates() -> None:
    priv1, jwk1 = _make_rsa_pair("k1")
    priv2, jwk2 = _make_rsa_pair("k2")
    rogue_priv, _ = _make_rsa_pair("k1")

    active_keys: list[dict[str, Any]] = [jwk1]
    fetch_calls = 0

    async def _fake_fetch(_url: str) -> dict[str, Any]:
        nonlocal fetch_calls
        fetch_calls += 1
        return {"keys": list(active_keys)}

    provider = ClerkJwtAuthProvider(
        issuer="https://clerk.example.dev",
        jwks_fetcher=_fake_fetch,
    )

    valid_tok = _sign_token(
        priv1,
        kid="k1",
        sub="user_alice",
        email="alice@example.com",
        name="Alice",
    )
    user = await provider.verify_token(valid_tok)
    assert user.user_id == "user_alice"
    assert user.email == "alice@example.com"
    assert user.name == "Alice"
    assert user.auth_mode == "clerk"
    assert fetch_calls == 1

    # Expired token fails
    expired_tok = _sign_token(priv1, kid="k1", sub="user_alice", exp_offset_s=-60)
    with pytest.raises(AuthError, match="expired"):
        await provider.verify_token(expired_tok)

    # Wrong signature fails
    rogue_tok = _sign_token(rogue_priv, kid="k1", sub="user_alice")
    with pytest.raises(AuthError):
        await provider.verify_token(rogue_tok)

    # Wrong issuer fails
    wrong_iss_tok = _sign_token(
        priv1, kid="k1", sub="user_alice", issuer="https://evil.example.dev"
    )
    with pytest.raises(AuthError):
        await provider.verify_token(wrong_iss_tok)

    # Key rotation: unknown kid triggers JWKS refresh once and validates k2
    active_keys = [jwk1, jwk2]
    rotated_tok = _sign_token(priv2, kid="k2", sub="user_bob")
    bob = await provider.verify_token(rotated_tok)
    assert bob.user_id == "user_bob"
    assert fetch_calls == 2


def test_cloud_auth_cors_and_multi_tenant_isolation() -> None:
    priv1, jwk1 = _make_rsa_pair("k1")

    async def _fake_fetch(_url: str) -> dict[str, Any]:
        return {"keys": [jwk1]}

    repo = InMemoryBlackboardRepository()
    dispatcher = EventDispatcher(repo)
    relay = EventRelay(repo, dispatcher)
    auth_provider = ClerkJwtAuthProvider(
        issuer="https://clerk.example.dev",
        jwks_fetcher=_fake_fetch,
    )
    user_store = DatabaseUserStore(
        repo=repo,
        cipher=ServerSecretCipher("w2-multi-tenant-master-key"),
        default_project_name="foundr-app",
    )
    state = DaemonState(
        repo=repo,
        dispatcher=dispatcher,
        relay=relay,
        decisions=DecisionService(repo),
        storage_mode="db",
        user_store=user_store,
        auth_mode="clerk",
        auth_provider=auth_provider,
        cors_origin_regex=r"^https://[a-z0-9-]+\.vercel\.app$",
    )
    client = TestClient(create_app(state))

    # Public routes work without token
    assert client.get("/api/health").status_code == 200
    cfg_res = client.get("/api/auth/config")
    assert cfg_res.status_code == 200
    assert cfg_res.json() == {"auth_mode": "clerk", "cloud_mode": True}

    # Unauthenticated request returns 401 WITH CORS headers for Vercel preview origins
    unauth_res = client.get(
        "/api/runs",
        headers={"Origin": "https://foundr-preview.vercel.app"},
    )
    assert unauth_res.status_code == 401
    assert (
        unauth_res.headers.get("access-control-allow-origin") == "https://foundr-preview.vercel.app"
    )

    alice_tok = _sign_token(priv1, kid="k1", sub="user_alice", email="alice@example.com")
    bob_tok = _sign_token(priv1, kid="k1", sub="user_bob", email="bob@example.com")
    alice_h = {"Authorization": f"Bearer {alice_tok}"}
    bob_h = {"Authorization": f"Bearer {bob_tok}"}

    # /api/auth/me reflects verified user
    me_res = client.get("/api/auth/me", headers=alice_h)
    assert me_res.status_code == 200
    assert me_res.json()["user_id"] == "user_alice"

    # Alice saves an encrypted key & creates a run
    key_res = client.post(
        "/api/settings/keys",
        headers=alice_h,
        json={"name": "API_KEY_1", "provider": "gemini", "secret": "AIzaSyAliceSecret123456"},
    )
    assert key_res.status_code == 200

    run_res = client.post(
        "/api/runs",
        headers=alice_h,
        json={"prompt": "Build Alice private SaaS"},
    )
    assert run_res.status_code == 200
    alice_run_id = run_res.json()["run"]["id"]
    assert run_res.json()["run"]["owner_user_id"] == "user_alice"

    # Cloud mode hides local-only OpenAI Codex CLI
    sub_res = client.get("/api/settings/subscriptions/openai", headers=alice_h)
    assert sub_res.status_code == 200
    assert sub_res.json()["cli_installed"] is False
    assert sub_res.json()["enabled"] is False

    # Bob sees empty lists for Alice's resources
    assert client.get("/api/runs", headers=bob_h).json() == []
    assert client.get("/api/chats", headers=bob_h).json() == []
    assert client.get("/api/settings/keys", headers=bob_h).json()["keys"] == []

    # Bob cannot read, mutate, or delete Alice's run directly
    for method, path in [
        ("GET", f"/api/runs/{alice_run_id}"),
        ("GET", f"/api/runs/{alice_run_id}/messages"),
        ("POST", f"/api/runs/{alice_run_id}/pause"),
        ("DELETE", f"/api/runs/{alice_run_id}"),
        ("GET", f"/api/preview/{alice_run_id}/url"),
    ]:
        resp = client.request(method, path, headers=bob_h)
        assert resp.status_code == 404

    # WebSocket enforces token + ownership
    with (
        pytest.raises(WebSocketDisconnect) as exc_unauth,
        client.websocket_connect(f"/ws/runs/{alice_run_id}"),
    ):
        pass
    assert exc_unauth.value.code == 4401

    with (
        pytest.raises(WebSocketDisconnect) as exc_bob,
        client.websocket_connect(f"/ws/runs/{alice_run_id}?token={bob_tok}"),
    ):
        pass
    assert exc_bob.value.code == 4404

    with client.websocket_connect(f"/ws/runs/{alice_run_id}?token={alice_tok}") as ws:
        ev = ws.receive_json()
        assert ev["run_id"] == alice_run_id
        assert ev["type"] == "run.created"


def test_create_cloud_app_and_deploy_blueprints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://user:pass@ep-test-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require",
    )
    monkeypatch.setenv("FOUNDRY_MASTER_KEY", "test-cloud-master-key")
    monkeypatch.setenv("CLERK_ISSUER", "https://foundry-test.clerk.accounts.dev")
    monkeypatch.setenv("FOUNDRY_CORS_ORIGINS", "https://foundr.ai, https://www.foundr.ai/")

    cloud_app = create_cloud_app()
    daemon: DaemonState = cloud_app.state.daemon
    assert daemon.storage_mode == "db"
    assert daemon.auth_mode == "clerk"
    assert "https://foundr.ai" in daemon.cors_origins
    assert "https://www.foundr.ai" in daemon.cors_origins
    assert daemon.cors_origin_regex == r"^https://[a-z0-9-]+\.vercel\.app$"

    render_cfg = yaml.safe_load(Path("render.yaml").read_text(encoding="utf-8"))
    svc = render_cfg["services"][0]
    assert svc["plan"] == "free"
    assert svc["healthCheckPath"] == "/api/health"
    assert "foundry.api.server:create_cloud_app --factory" in svc["startCommand"]

    vercel_cfg = json.loads(Path("dashboard/vercel.json").read_text(encoding="utf-8"))
    assert vercel_cfg["framework"] == "vite"
    assert vercel_cfg["outputDirectory"] == "dist"
    assert vercel_cfg["rewrites"] == [{"source": "/(.*)", "destination": "/index.html"}]
