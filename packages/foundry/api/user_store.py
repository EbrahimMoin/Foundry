"""User-scoped settings and encrypted secret stores (`LocalFileUserStore`, `DatabaseUserStore`)."""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from foundry.api.schemas import ApiKeyPublicRecord, ApiKeysStatusResponse
from foundry.blackboard.repository import BlackboardRepository
from foundry.config.catalog import get_provider_catalog_entry
from foundry.config.loader import (
    default_agent_roster_config,
    default_api_keys_registry,
    default_foundry_config,
    default_models_config,
    default_project_config,
    ensure_subscription_provider,
    load_agent_roster_config,
    load_api_keys_registry,
    load_foundry_config,
    load_models_config,
    load_project_config,
    save_agent_roster_config,
    save_api_keys_registry,
    save_models_config,
    save_project_config,
)
from foundry.config.schemas import (
    AgentRosterConfig,
    ApiKeyEntry,
    ApiKeysRegistryConfig,
    FoundryGlobalConfig,
    ModelsConfig,
    ProjectConfig,
    normalize_api_key_var_name,
)
from foundry.security.vault import (
    CredentialVault,
    MappingSecretReader,
    SecretReader,
    ServerSecretCipher,
    VaultError,
)


def mask_secret(secret: str) -> str:
    """Return a non-reversible masked preview for UI display."""
    stripped = secret.strip()
    if len(stripped) >= 10:
        return f"{stripped[:3]}••••{stripped[-4:]}"
    if len(stripped) >= 5:
        return f"••••{stripped[-2:]}"
    return "••••"


def provider_label(provider_id: str) -> str:
    """Resolve friendly display label for a provider catalog ID."""
    entry = get_provider_catalog_entry(provider_id)
    return entry.label if entry is not None else provider_id


def _normalize_provider_id(raw_provider: str) -> str:
    cleaned = raw_provider.strip().lower() or "custom"
    cat = get_provider_catalog_entry(cleaned)
    return cat.id if cat is not None else cleaned


def _build_public_key_records(
    registry: ApiKeysRegistryConfig,
    roster: AgentRosterConfig,
) -> list[ApiKeyPublicRecord]:
    assigned_map: dict[str, list[str]] = defaultdict(list)
    for slot in roster.agents:
        if slot.api_key_var:
            assigned_map[slot.api_key_var].append(slot.name)
    return [
        ApiKeyPublicRecord(
            name=entry.name,
            provider=entry.provider,
            provider_label=provider_label(entry.provider),
            key_ref=entry.key_ref,
            masked_preview=entry.masked_preview,
            backend=entry.backend,
            assigned_agents=assigned_map.get(entry.name, []),
            created_at=entry.created_at,
        )
        for entry in registry.keys
    ]


@runtime_checkable
class UserConfigStore(Protocol):
    """Per-user settings, agent roster, project policy, and encrypted API key persistence."""

    async def load_models(self, user_id: str) -> ModelsConfig: ...

    async def save_models(self, user_id: str, cfg: ModelsConfig) -> ModelsConfig: ...

    async def load_roster(self, user_id: str) -> AgentRosterConfig: ...

    async def save_roster(self, user_id: str, roster: AgentRosterConfig) -> AgentRosterConfig: ...

    async def load_project(self, user_id: str) -> ProjectConfig: ...

    async def save_project(self, user_id: str, project: ProjectConfig) -> ProjectConfig: ...

    async def load_keys_registry(self, user_id: str) -> ApiKeysRegistryConfig: ...

    async def get_keys_status(self, user_id: str) -> ApiKeysStatusResponse: ...

    async def upsert_key(
        self,
        user_id: str,
        *,
        name: str,
        secret: str,
        provider: str,
        passphrase: str | None = None,
    ) -> ApiKeyPublicRecord: ...

    async def delete_key(self, user_id: str, name: str) -> bool: ...

    async def get_decrypted_secret(
        self,
        user_id: str,
        key_name: str,
        key_ref: str,
    ) -> str | None: ...

    async def build_secret_reader(self, user_id: str) -> SecretReader: ...

    async def unlock_vault(self, user_id: str, passphrase: str) -> ApiKeysStatusResponse: ...


@dataclass
class LocalFileUserStore:
    """Single-user local YAML + `CredentialVault` backend for CLI and `--state-file` runs."""

    config_dir: Path
    project_dir: Path
    get_passphrase: Callable[[], str | None] = lambda: None
    set_passphrase: Callable[[str | None], None] = lambda _val: None

    def _load_foundry(self) -> FoundryGlobalConfig:
        path = self.config_dir / "foundry.yaml"
        return load_foundry_config(path) if path.is_file() else default_foundry_config()

    def _open_vault(
        self,
        passphrase_override: str | None = None,
    ) -> tuple[CredentialVault, Path, str | None]:
        cfg = self._load_foundry()
        vault_path = Path(cfg.secrets.vault_path).expanduser()
        resolved_passphrase = (
            passphrase_override
            or self.get_passphrase()
            or os.environ.get("FOUNDRY_VAULT_PASSPHRASE")
        )
        vault = CredentialVault(
            vault_path=vault_path,
            passphrase=resolved_passphrase,
            backend_order=cfg.secrets.backend_order,
        )
        return vault, vault_path, resolved_passphrase

    async def load_models(self, user_id: str) -> ModelsConfig:
        del user_id
        path = self.config_dir / "models.yaml"
        return load_models_config(path) if path.is_file() else default_models_config()

    async def save_models(self, user_id: str, cfg: ModelsConfig) -> ModelsConfig:
        del user_id
        save_models_config(cfg, self.config_dir / "models.yaml")
        return cfg

    async def load_roster(self, user_id: str) -> AgentRosterConfig:
        del user_id
        path = self.config_dir / "agents.yaml"
        return load_agent_roster_config(path) if path.is_file() else default_agent_roster_config()

    async def save_roster(self, user_id: str, roster: AgentRosterConfig) -> AgentRosterConfig:
        del user_id
        save_agent_roster_config(roster, self.config_dir / "agents.yaml")
        return roster

    async def load_project(self, user_id: str) -> ProjectConfig:
        del user_id
        path = self.project_dir / ".foundry" / "project.yaml"
        return (
            load_project_config(path)
            if path.is_file()
            else default_project_config(name=self.project_dir.name)
        )

    async def save_project(self, user_id: str, project: ProjectConfig) -> ProjectConfig:
        del user_id
        save_project_config(project, self.project_dir / ".foundry" / "project.yaml")
        return project

    async def load_keys_registry(self, user_id: str) -> ApiKeysRegistryConfig:
        del user_id
        path = self.config_dir / "api_keys.yaml"
        return load_api_keys_registry(path) if path.is_file() else default_api_keys_registry()

    async def get_keys_status(self, user_id: str) -> ApiKeysStatusResponse:
        vault, vault_path, resolved_passphrase = self._open_vault()
        backend = vault.active_backend
        vault_unlocked = backend == "keyring" or bool(resolved_passphrase)
        registry = await self.load_keys_registry(user_id)
        roster = await self.load_roster(user_id)
        return ApiKeysStatusResponse(
            backend=backend,
            vault_unlocked=vault_unlocked,
            vault_exists=vault_path.exists(),
            keys=_build_public_key_records(registry, roster),
        )

    async def upsert_key(
        self,
        user_id: str,
        *,
        name: str,
        secret: str,
        provider: str,
        passphrase: str | None = None,
    ) -> ApiKeyPublicRecord:
        norm_name = normalize_api_key_var_name(name)
        cleaned_secret = secret.strip()
        if not cleaned_secret:
            raise VaultError("API key secret cannot be empty")
        vault, _, _ = self._open_vault(passphrase)
        key_ref = f"vault:var_{norm_name.lower()}"
        backend = vault.set_secret(key_ref, cleaned_secret)
        if passphrase:
            self.set_passphrase(passphrase)

        entry = ApiKeyEntry(
            name=norm_name,
            provider=_normalize_provider_id(provider),
            key_ref=key_ref,
            masked_preview=mask_secret(cleaned_secret),
            backend=backend,
        )
        registry = await self.load_keys_registry(user_id)
        remaining = [item for item in registry.keys if item.name != norm_name]
        remaining.append(entry)
        remaining.sort(key=lambda item: item.name)
        save_api_keys_registry(
            ApiKeysRegistryConfig(keys=remaining),
            self.config_dir / "api_keys.yaml",
        )
        roster = await self.load_roster(user_id)
        assigned = [slot.name for slot in roster.agents if slot.api_key_var == norm_name]
        return ApiKeyPublicRecord(
            name=entry.name,
            provider=entry.provider,
            provider_label=provider_label(entry.provider),
            key_ref=entry.key_ref,
            masked_preview=entry.masked_preview,
            backend=entry.backend,
            assigned_agents=assigned,
            created_at=entry.created_at,
        )

    async def delete_key(self, user_id: str, name: str) -> bool:
        norm_name = normalize_api_key_var_name(name)
        registry = await self.load_keys_registry(user_id)
        target = next((item for item in registry.keys if item.name == norm_name), None)
        if target is None:
            return False
        vault, _, _ = self._open_vault()
        vault.delete_secret(target.key_ref)
        save_api_keys_registry(
            ApiKeysRegistryConfig(keys=[item for item in registry.keys if item.name != norm_name]),
            self.config_dir / "api_keys.yaml",
        )
        return True

    async def get_decrypted_secret(
        self,
        user_id: str,
        key_name: str,
        key_ref: str,
    ) -> str | None:
        del user_id, key_name
        vault, _, _ = self._open_vault()
        try:
            return vault.get_secret(key_ref, allow_env_fallback=True)
        except VaultError:
            return None

    async def build_secret_reader(self, user_id: str) -> SecretReader:
        del user_id
        vault, _, _ = self._open_vault()
        return vault

    async def unlock_vault(self, user_id: str, passphrase: str) -> ApiKeysStatusResponse:
        vault, vault_path, _ = self._open_vault(passphrase)
        if vault.active_backend == "encrypted_vault" and vault_path.exists():
            _ = vault.list_keys()
        self.set_passphrase(passphrase)
        return await self.get_keys_status(user_id)


@dataclass
class DatabaseUserStore:
    """Zero-disk Postgres-backed per-user settings and HKDF+Fernet encrypted API keys."""

    repo: BlackboardRepository
    cipher: ServerSecretCipher
    default_project_name: str = "app"

    async def load_models(self, user_id: str) -> ModelsConfig:
        rec = await self.repo.get_user_settings(user_id)
        if rec is None or not rec.models_json:
            return default_models_config()
        return ensure_subscription_provider(ModelsConfig.model_validate(rec.models_json))

    async def save_models(self, user_id: str, cfg: ModelsConfig) -> ModelsConfig:
        payload = cfg.model_dump(mode="json", by_alias=True, exclude_none=True)
        await self.repo.upsert_user_settings(user_id, models_json=payload)
        return cfg

    async def load_roster(self, user_id: str) -> AgentRosterConfig:
        rec = await self.repo.get_user_settings(user_id)
        if rec is None or not rec.agents_json:
            return default_agent_roster_config()
        return AgentRosterConfig.model_validate(rec.agents_json)

    async def save_roster(self, user_id: str, roster: AgentRosterConfig) -> AgentRosterConfig:
        payload = roster.model_dump(mode="json", by_alias=True, exclude_none=True)
        await self.repo.upsert_user_settings(user_id, agents_json=payload)
        return roster

    async def load_project(self, user_id: str) -> ProjectConfig:
        rec = await self.repo.get_user_settings(user_id)
        if rec is None or not rec.project_json:
            return default_project_config(name=self.default_project_name)
        return ProjectConfig.model_validate(rec.project_json)

    async def save_project(self, user_id: str, project: ProjectConfig) -> ProjectConfig:
        payload = project.model_dump(mode="json", by_alias=True, exclude_none=True)
        await self.repo.upsert_user_settings(user_id, project_json=payload)
        return project

    async def load_keys_registry(self, user_id: str) -> ApiKeysRegistryConfig:
        rows = await self.repo.list_user_api_keys(user_id)
        return ApiKeysRegistryConfig(
            keys=[
                ApiKeyEntry(
                    name=row.key_name,
                    provider=row.provider,
                    key_ref=row.key_ref,
                    masked_preview=row.masked_preview,
                    backend="cloud_encrypted",
                    created_at=row.created_at,
                )
                for row in rows
            ]
        )

    async def get_keys_status(self, user_id: str) -> ApiKeysStatusResponse:
        registry = await self.load_keys_registry(user_id)
        roster = await self.load_roster(user_id)
        return ApiKeysStatusResponse(
            backend="cloud_encrypted",
            vault_unlocked=True,
            vault_exists=True,
            keys=_build_public_key_records(registry, roster),
        )

    async def upsert_key(
        self,
        user_id: str,
        *,
        name: str,
        secret: str,
        provider: str,
        passphrase: str | None = None,
    ) -> ApiKeyPublicRecord:
        del passphrase
        norm_name = normalize_api_key_var_name(name)
        cleaned_secret = secret.strip()
        if not cleaned_secret:
            raise VaultError("API key secret cannot be empty")
        norm_provider = _normalize_provider_id(provider)
        key_ref = f"vault:var_{norm_name.lower()}"
        masked = mask_secret(cleaned_secret)
        ciphertext = self.cipher.encrypt(cleaned_secret)
        stored = await self.repo.upsert_user_api_key(
            user_id=user_id,
            key_name=norm_name,
            provider=norm_provider,
            key_ref=key_ref,
            masked_preview=masked,
            ciphertext=ciphertext,
        )
        roster = await self.load_roster(user_id)
        assigned = [slot.name for slot in roster.agents if slot.api_key_var == norm_name]
        return ApiKeyPublicRecord(
            name=stored.key_name,
            provider=stored.provider,
            provider_label=provider_label(stored.provider),
            key_ref=stored.key_ref,
            masked_preview=stored.masked_preview,
            backend="cloud_encrypted",
            assigned_agents=assigned,
            created_at=stored.created_at,
        )

    async def delete_key(self, user_id: str, name: str) -> bool:
        norm_name = normalize_api_key_var_name(name)
        return await self.repo.delete_user_api_key(user_id, norm_name)

    async def get_decrypted_secret(
        self,
        user_id: str,
        key_name: str,
        key_ref: str,
    ) -> str | None:
        del key_ref
        norm_name = normalize_api_key_var_name(key_name)
        row = await self.repo.get_user_api_key(user_id, norm_name)
        if row is None:
            return None
        return self.cipher.decrypt(row.ciphertext)

    async def build_secret_reader(self, user_id: str) -> SecretReader:
        rows = await self.repo.list_user_api_keys(user_id)
        secrets_map: dict[str, str] = {}
        for row in rows:
            plaintext = self.cipher.decrypt(row.ciphertext)
            secrets_map[row.key_ref] = plaintext
            secrets_map[row.key_name] = plaintext
        return MappingSecretReader(secrets_map, allow_env_fallback=False)

    async def unlock_vault(self, user_id: str, passphrase: str) -> ApiKeysStatusResponse:
        del passphrase
        return await self.get_keys_status(user_id)
