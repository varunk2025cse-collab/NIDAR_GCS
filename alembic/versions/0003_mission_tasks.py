"""Orchestrator tasks (Stage D).

Adds ``mission_tasks``. Additive only: no existing table, column or row is
changed. Idempotent against a database whose baseline was created from the
current models (0001 uses ``metadata.create_all``).

Approved target (2026-12-20): ``nidar_gcs_test`` only. Not the bench database.

Revision ID: 0003_mission_tasks
Revises: 0002_sector_reassignments
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import context, op

revision: str = "0003_mission_tasks"
down_revision: str | None = "0002_sector_reassignments"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OPEN = "state NOT IN ('COMPLETED', 'CANCELLED')"


def upgrade() -> None:
    if not context.is_offline_mode() and sa.inspect(op.get_bind()).has_table("mission_tasks"):
        return
    op.create_table(
        "mission_tasks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("mission_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("missions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task_type", sa.String(32), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("priority", sa.Integer, nullable=False, server_default="0"),
        sa.Column("sector_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("search_sectors.id", ondelete="CASCADE")),
        sa.Column("survivor_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("survivors.id", ondelete="SET NULL")),
        sa.Column("delivery_task_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("delivery_tasks.id", ondelete="SET NULL")),
        sa.Column("parent_task_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("mission_tasks.id", ondelete="SET NULL")),
        sa.Column("subject_drone_uuid", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("drones.id", ondelete="SET NULL")),
        sa.Column("assigned_drone_uuid", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("drones.id", ondelete="SET NULL")),
        sa.Column("attempt", sa.Integer, nullable=False, server_default="0"),
        sa.Column("blocked_reason", sa.String(256)),
        sa.Column("state_changed_at", sa.DateTime(timezone=True)),
        sa.Column("evidence", postgresql.JSONB, nullable=False, server_default="{}"),
    )
    op.create_index("ix_mission_tasks_created_at", "mission_tasks", ["created_at"])
    op.create_index("ix_mission_tasks_mission_state", "mission_tasks", ["mission_id", "state"])
    op.create_index("uq_mission_tasks_open_sector", "mission_tasks", ["sector_id"],
                    unique=True,
                    postgresql_where=sa.text(f"sector_id IS NOT NULL AND {_OPEN}"))
    op.create_index("uq_mission_tasks_open_survivor_type", "mission_tasks",
                    ["survivor_id", "task_type"], unique=True,
                    postgresql_where=sa.text(f"survivor_id IS NOT NULL AND {_OPEN}"))


def downgrade() -> None:
    op.drop_index("uq_mission_tasks_open_survivor_type", table_name="mission_tasks")
    op.drop_index("uq_mission_tasks_open_sector", table_name="mission_tasks")
    op.drop_index("ix_mission_tasks_mission_state", table_name="mission_tasks")
    op.drop_index("ix_mission_tasks_created_at", table_name="mission_tasks")
    op.drop_table("mission_tasks")
