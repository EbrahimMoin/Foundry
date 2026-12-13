"""Add owner_user_id on runs plus user_settings and encrypted user_api_keys tables.

Revision ID: 0003_cloud_multi_tenant_and_settings
Revises: 0002_features_and_verify_kind
Create Date: 2026-12-13
"""

from __future__ import annotations

from alembic import op

revision = "0003_cloud_multi_tenant_and_settings"
down_revision = "0002_features_and_verify_kind"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS owner_user_id text;")
    op.execute(
        "CREATE INDEX IF NOT EXISTS runs_owner_user_idx ON runs (owner_user_id, started_at DESC);"
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id      text PRIMARY KEY,
            models_json  jsonb NOT NULL DEFAULT '{}'::jsonb,
            agents_json  jsonb NOT NULL DEFAULT '{}'::jsonb,
            project_json jsonb NOT NULL DEFAULT '{}'::jsonb,
            updated_at   timestamptz NOT NULL DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS user_api_keys (
            user_id         text NOT NULL,
            key_name        text NOT NULL,
            provider        text NOT NULL DEFAULT 'custom',
            key_ref         text NOT NULL,
            masked_preview  text NOT NULL,
            ciphertext      text NOT NULL,
            key_version     smallint NOT NULL DEFAULT 1,
            created_at      timestamptz NOT NULL DEFAULT now(),
            updated_at      timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (user_id, key_name)
        );
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS user_api_keys;")
    op.execute("DROP TABLE IF EXISTS user_settings;")
    op.execute("DROP INDEX IF EXISTS runs_owner_user_idx;")
    op.execute("ALTER TABLE runs DROP COLUMN IF EXISTS owner_user_id;")
