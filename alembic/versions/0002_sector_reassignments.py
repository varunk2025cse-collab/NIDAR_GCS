"""Sector reassignment proposals (automatic scout-failure handling).

Adds ``sector_reassignments``. Additive only: no existing table, column or
row is changed. Idempotent against a database whose baseline was created
from the current models (0001 uses ``metadata.create_all``).

Revision ID: 0002_sector_reassignments
Revises: 0001_initial
Create Date: 2026-11-26
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import context, op

revision: str = "0002_sector_reassignments"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # A baseline created from today's models (0001 uses create_all) already has
    # the table. Offline (--sql) rendering has no connection to inspect.
    if not context.is_offline_mode() and sa.inspect(op.get_bind()).has_table(
            "sector_reassignments"):
        return
    op.create_table(
        "sector_reassignments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("proposal_code", sa.String(32), nullable=False, unique=True),
        sa.Column("mission_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("missions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("failed_drone_id", sa.String(32), nullable=False),
        sa.Column("replacement_drone_id", sa.String(32)),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("decided_by", sa.String(64)),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("record", postgresql.JSONB, nullable=False, server_default="{}"),
    )
    op.create_index("ix_sector_reassignments_mission_state", "sector_reassignments",
                    ["mission_id", "state"])
    op.create_index("ix_sector_reassignments_created_at", "sector_reassignments",
                    ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_sector_reassignments_created_at", table_name="sector_reassignments")
    op.drop_index("ix_sector_reassignments_mission_state", table_name="sector_reassignments")
    op.drop_table("sector_reassignments")
