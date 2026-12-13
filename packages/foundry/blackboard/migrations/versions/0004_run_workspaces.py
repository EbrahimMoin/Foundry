"""Add run_workspaces table for sleep-safe workspace tar snapshots and diffs.

Revision ID: 0004_run_workspaces
Revises: 0003_cloud_multi_tenant_and_settings
Create Date: 2026-12-13
"""

from __future__ import annotations

from alembic import op

revision = "0004_run_workspaces"
down_revision = "0003_cloud_multi_tenant_and_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS run_workspaces (
            run_id            text PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
            base_sha          text,
            head_sha          text,
            file_count        integer NOT NULL DEFAULT 0,
            archive_bytes     integer NOT NULL DEFAULT 0,
            archive_gzip      bytea NOT NULL,
            manifest_json     jsonb NOT NULL DEFAULT '[]'::jsonb,
            diff_summary_json jsonb NOT NULL DEFAULT '[]'::jsonb,
            updated_at        timestamptz NOT NULL DEFAULT now()
        );
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS run_workspaces;")
