"""Offline $0 unit tests for Slice W1: Neon DSN, ServerSecretCipher, and DatabaseUserStore."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from foundry.api import DaemonState, create_app
from foundry.api.user_store import DatabaseUserStore
from foundry.blackboard import (
    EventDispatcher,
    EventRelay,
    InMemoryBlackboardRepository,
    JsonFileBlackboardRepository,
)
from foundry.blackboard.dsn import (
    DEFAULT_BLACKBOARD_DSN,
    is_local_docker_dsn,
    is_pooled_dsn,
    prepare_asyncpg_dsn_and_connect_args,
    prepare_raw_asyncpg_dsn_and_kwargs,
    resolve_dsn,
    resolve_unpooled_dsn,
)
from foundry.config.schemas import BillingMode, ProviderConfig, TransportKind
from foundry.decisions import DecisionService
from foundry.gateway.protocol import GatewayRequest, GatewayResponse
from foundry.gateway.router import ModelGateway
from foundry.security.vault import MappingSecretReader, ServerSecretCipher, VaultError


def test_dsn_resolution_priority_and_unpooled(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "FOUNDRY_DATABASE_URL",
        "DATABASE_URL",
        "POSTGRES_URL",
        "FOUNDRY_DATABASE_URL_UNPOOLED",
        "DATABASE_URL_UNPOOLED",
        "POSTGRES_URL_NON_POOLING",
    ):
        monkeypatch.delenv(var, raising=False)

    assert resolve_dsn() == DEFAULT_BLACKBOARD_DSN
    assert resolve_unpooled_dsn() == DEFAULT_BLACKBOARD_DSN
    assert is_local_docker_dsn(DEFAULT_BLACKBOARD_DSN) is True

    monkeypatch.setenv("POSTGRES_URL", "postgres://pg:pw@db.example.com:5432/app")
    assert resolve_dsn() == "postgres://pg:pw@db.example.com:5432/app"

    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://u:p@ep-abc-pooler.aws.neon.tech/db?sslmode=require"
    )
    assert resolve_dsn() == "postgresql://u:p@ep-abc-pooler.aws.neon.tech/db?sslmode=require"
    assert resolve_unpooled_dsn() == resolve_dsn()

    monkeypatch.setenv(
        "DATABASE_URL_UNPOOLED",
        "postgresql://u:p@ep-abc.aws.neon.tech/db?sslmode=require",
    )
    assert resolve_unpooled_dsn() == "postgresql://u:p@ep-abc.aws.neon.tech/db?sslmode=require"

    monkeypatch.setenv("FOUNDRY_DATABASE_URL", "postgresql://override:pw@db.host:5432/f")
    assert resolve_dsn() == "postgresql://override:pw@db.host:5432/f"


def test_neon_pooler_ssl_and_query_stripping() -> None:
    neon_url = (
        "postgres://neondb_owner:secret@ep-cool-fire-1234-pooler.us-east-2.aws.neon.tech"
        "/neondb?sslmode=require&channel_binding=require&application_name=foundry"
    )
    assert is_local_docker_dsn(neon_url) is False
    assert is_pooled_dsn(neon_url) is True

    sa_url, sa_kwargs = prepare_asyncpg_dsn_and_connect_args(neon_url)
    assert sa_url.startswith("postgresql+asyncpg://")
    assert "sslmode" not in sa_url
    assert "channel_binding" not in sa_url
    assert "application_name=foundry" in sa_url
    assert sa_kwargs == {"ssl": True, "statement_cache_size": 0}

    raw_url, raw_kwargs = prepare_raw_asyncpg_dsn_and_kwargs(neon_url)
    assert raw_url.startswith("postgresql://")
    assert raw_kwargs == {"ssl": True, "statement_cache_size": 0}

    local_url, local_kwargs = prepare_asyncpg_dsn_and_connect_args(DEFAULT_BLACKBOARD_DSN)
    assert local_url.startswith("postgresql+asyncpg://foundry:foundry_local_dev@127.0.0.1:5433/")
    assert local_kwargs == {}
    assert is_local_docker_dsn(DEFAULT_BLACKBOARD_DSN) is True
    assert is_pooled_dsn(DEFAULT_BLACKBOARD_DSN) is False


def test_server_secret_cipher_and_mapping_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FOUNDRY_MASTER_KEY", raising=False)
    with pytest.raises(VaultError, match="FOUNDRY_MASTER_KEY"):
        ServerSecretCipher()

    cipher = ServerSecretCipher("master-secret-alpha")
    ct1 = cipher.encrypt("sk-test-secret-value-1234")
    ct2 = cipher.encrypt("sk-test-secret-value-1234")
    assert ct1 != ct2
    assert "sk-test-secret-value-1234" not in ct1
    assert cipher.decrypt(ct1) == "sk-test-secret-value-1234"
    assert cipher.decrypt(ct2) == "sk-test-secret-value-1234"

    wrong_cipher = ServerSecretCipher("master-secret-beta")
    with pytest.raises(VaultError):
        wrong_cipher.decrypt(ct1)

    monkeypatch.setenv("OPENAI_API_KEY", "host-env-key-must-not-leak")
    reader = MappingSecretReader({"vault:var_api_key_1": "sk-user-only"}, allow_env_fallback=False)
    assert reader.get_secret("vault:var_api_key_1") == "sk-user-only"
    assert reader.get_secret("var_api_key_1") == "sk-user-only"
    assert reader.get_secret("vault:openai") is None


def test_database_user_store_api_end_to_end_zero_disk_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = InMemoryBlackboardRepository()
    cipher = ServerSecretCipher("cloud-test-master-key")
    user_store = DatabaseUserStore(repo=repo, cipher=cipher, default_project_name="foundr-web")
    cfg_dir = tmp_path / "unused_cfg"
    proj_dir = tmp_path / "unused_proj"

    state = DaemonState(
        repo=repo,
        dispatcher=EventDispatcher(repo),
        relay=EventRelay(repo, EventDispatcher(repo)),
        decisions=DecisionService(repo),
        config_dir=cfg_dir,
        project_dir=proj_dir,
        storage_mode="db",
        user_store=user_store,
    )
    client = TestClient(create_app(state))

    # Runtime reports cloud_encrypted without requiring local foundry.yaml
    runtime_res = client.get("/api/settings/runtime")
    assert runtime_res.status_code == 200
    assert runtime_res.json()["secrets_backends"] == ["cloud_encrypted"]

    # Cloud key vault is unlocked by default (no local passphrase gate)
    keys_res = client.get("/api/settings/keys")
    assert keys_res.status_code == 200
    assert keys_res.json()["backend"] == "cloud_encrypted"
    assert keys_res.json()["vault_unlocked"] is True
    assert keys_res.json()["keys"] == []

    # Save API key -> encrypted ciphertext stored in repo, never plaintext
    upsert_res = client.post(
        "/api/settings/keys",
        json={"name": "api key 1", "provider": "openai", "secret": "sk-cloud-demo-secret-9876"},
    )
    assert upsert_res.status_code == 200
    upsert_body = upsert_res.json()
    assert upsert_body["name"] == "API_KEY_1"
    assert upsert_body["backend"] == "cloud_encrypted"
    assert upsert_body["masked_preview"] == "sk-••••9876"

    stored_rows = client.app.state.daemon.repo._user_api_keys  # type: ignore[attr-defined]
    assert ("local", "API_KEY_1") in stored_rows
    assert "sk-cloud-demo-secret-9876" not in stored_rows[("local", "API_KEY_1")].ciphertext

    # Create profile & agent bound to API_KEY_1 (stored in DB user_settings, zero YAML on disk)
    prof_res = client.put(
        "/api/settings/models/profiles",
        json={
            "profile_name": "cloud_coder",
            "auth_source": "api_key",
            "api_key_var": "API_KEY_1",
            "model": "gpt-4.1-mini",
        },
    )
    assert prof_res.status_code == 200
    assert "@cloud_coder" in prof_res.json()["profiles"]

    agents_res = client.post(
        "/api/settings/agents",
        json={
            "name": "Cloud Implementer",
            "layer": 3,
            "role": "implementer",
            "domain": "backend",
            "parent_id": "lead_backend",
            "model_profile": "@cloud_coder",
            "auth_source": "api_key",
            "api_key_var": "API_KEY_1",
            "model_name": "gpt-4.1-mini",
        },
    )
    assert agents_res.status_code == 200
    assert any(a["name"] == "Cloud Implementer" for a in agents_res.json()["agents"])

    # Autonomy & data policy also persist in DB without touching .foundry/project.yaml
    auto_res = client.put("/api/settings/autonomy", json={"preset": "architect"})
    assert auto_res.status_code == 200
    assert auto_res.json()["preset"] == "architect"

    policy_res = client.put("/api/settings/data-policy", json={"allow_free_tier": True})
    assert policy_res.status_code == 200
    assert policy_res.json()["allow_free_tier"] is True

    # Test connection reads decrypted key from DB via MappingSecretReader
    observed_keys: list[str | None] = []

    class _FakeTransport:
        name = "openai_compat"

        def __init__(self, vault: Any) -> None:
            self._vault = vault

        async def complete(
            self,
            provider_id: str,
            provider_cfg: ProviderConfig,
            model: str,
            request: GatewayRequest,
        ) -> GatewayResponse:
            observed_keys.append(self._vault.get_secret(provider_cfg.key_ref or provider_id))
            return GatewayResponse(
                content="pong",
                model=model,
                provider_id=provider_id,
                transport=TransportKind.OPENAI_COMPAT,
                billing_mode=BillingMode.PAID_API,
                tokens_in=5,
                tokens_out=2,
                latency_ms=12,
            )

        async def healthcheck(self) -> Any:
            return None

        async def aclose(self) -> None:
            return None

    class _MockGateway(ModelGateway):
        def __init__(self, models_cfg: Any, **kwargs: Any) -> None:
            vault = kwargs["vault"]
            super().__init__(
                models_cfg,
                **kwargs,
                transports={TransportKind.OPENAI_COMPAT: _FakeTransport(vault)},
            )

    monkeypatch.setattr("foundry.api.routes.ModelGateway", _MockGateway)
    conn_res = client.post(
        "/api/settings/test-connection",
        json={"auth_source": "api_key", "api_key_var": "API_KEY_1", "model": "gpt-4.1-mini"},
    )
    assert conn_res.status_code == 200
    assert conn_res.json()["ok"] is True
    assert observed_keys == ["sk-cloud-demo-secret-9876"]

    # Delete key removes row and unbinds Cloud Implementer slot
    del_res = client.delete("/api/settings/keys/API_KEY_1")
    assert del_res.status_code == 200
    roster_after = client.get("/api/settings/agents").json()["agents"]
    cloud_impl = next(a for a in roster_after if a["name"] == "Cloud Implementer")
    assert cloud_impl["api_key_var"] is None
    assert cloud_impl["auth_source"] == "profile_default"

    # Zero files created on disk in cfg_dir / proj_dir
    assert not cfg_dir.exists()
    assert not proj_dir.exists()


@pytest.mark.asyncio
async def test_run_owner_isolation_and_json_repo_persistence(tmp_path: Path) -> None:
    state_file = tmp_path / "cloud_state.json"
    repo = JsonFileBlackboardRepository(state_file)
    await repo.create_run(project_id="proj-a", budget_usd=5.0, owner_user_id="user_alice")
    await repo.create_run(project_id="proj-b", budget_usd=5.0, owner_user_id="user_bob")
    await repo.upsert_user_settings("user_alice", project_json={"name": "alice-app"})
    await repo.upsert_user_api_key(
        user_id="user_alice",
        key_name="API_KEY_1",
        provider="gemini",
        key_ref="vault:var_api_key_1",
        masked_preview="AIz••••abcd",
        ciphertext='{"v":1}',
    )

    reloaded = JsonFileBlackboardRepository(state_file)
    alice_runs = await reloaded.list_runs(owner_user_id="user_alice")
    assert [r.project_id for r in alice_runs] == ["proj-a"]
    alice_settings = await reloaded.get_user_settings("user_alice")
    assert alice_settings is not None
    assert alice_settings.project_json["name"] == "alice-app"
    alice_keys = await reloaded.list_user_api_keys("user_alice")
    assert len(alice_keys) == 1
    assert alice_keys[0].key_name == "API_KEY_1"
