"""Durable mission-start execution journal; keep task history on re-plan.

* ``mission_executions`` and ``mission_execution_steps`` (outbox): intent is
  committed before any aircraft command, outcomes after (D3 remediation D-3).
* ``mission_tasks.sector_id`` becomes ON DELETE SET NULL, so clearing a plan
  keeps the (cancelled) task rows instead of cascading them away.

Additive except for the foreign-key action change. NOT applied anywhere yet:
applying it to ``nidar_gcs_test`` needs the user's approval. The bench
database is not a target.

Revision ID: 0005_execution_journal
Revises: 0004_one_task_per_aircraft
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import context, op

revision: str = "0005_execution_journal"
down_revision: str | None = "0004_one_task_per_aircraft"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TS = dict(server_default=sa.text("now()"), nullable=False)
_NEW_FK = "fk_mission_tasks_sector_id_search_sectors"


def _sector_fk_name() -> str:
    """The existing FK's real name (convention-named or Postgres-default)."""
    if context.is_offline_mode():
        return _NEW_FK
    for fk in sa.inspect(op.get_bind()).get_foreign_keys("mission_tasks"):
        if fk["constrained_columns"] == ["sector_id"]:
            return fk["name"]
    raise RuntimeError("mission_tasks.sector_id foreign key not found")


def upgrade() -> None:
    op.create_table(
        "mission_executions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("mission_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("missions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("run_token", sa.String(32), nullable=False, unique=True),
        sa.Column("phase", sa.String(32)),
        sa.Column("started_by", postgresql.UUID(as_uuid=True)),
        sa.Column("detail", sa.String(512)),
        sa.Column("state_changed_at", sa.DateTime(timezone=True)),
        sa.Column("evidence", postgresql.JSONB(), nullable=False,
                  server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), **_TS),
        sa.Column("updated_at", sa.DateTime(timezone=True), **_TS),
    )
    op.create_index("uq_mission_executions_one_active", "mission_executions", ["mission_id"],
                    unique=True,
                    postgresql_where=sa.text("state IN ('PREPARED', 'DISPATCHING')"))
    op.create_table(
        "mission_execution_steps",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("execution_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("mission_executions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("mission_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("missions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("phase", sa.String(32), nullable=False),
        sa.Column("drone_id", sa.String(32), nullable=False),
        sa.Column("command_type", sa.String(32), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False, unique=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("dispatched_at", sa.DateTime(timezone=True)),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("result", postgresql.JSONB(), nullable=False,
                  server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), **_TS),
        sa.Column("updated_at", sa.DateTime(timezone=True), **_TS),
    )
    op.create_index("ix_mission_execution_steps_execution", "mission_execution_steps",
                    ["execution_id"])
    op.drop_constraint(_sector_fk_name(), "mission_tasks", type_="foreignkey")
    op.create_foreign_key(_NEW_FK, "mission_tasks", "search_sectors",
                          ["sector_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    op.drop_constraint(_sector_fk_name(), "mission_tasks", type_="foreignkey")
    op.create_foreign_key(_NEW_FK, "mission_tasks", "search_sectors",
                          ["sector_id"], ["id"], ondelete="CASCADE")
    op.drop_index("ix_mission_execution_steps_execution", "mission_execution_steps")
    op.drop_table("mission_execution_steps")
    op.drop_index("uq_mission_executions_one_active", "mission_executions")
    op.drop_table("mission_executions")
