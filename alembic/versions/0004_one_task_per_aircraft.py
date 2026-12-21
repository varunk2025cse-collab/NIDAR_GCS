"""One held task per aircraft (Stage D, phase D2).

Adds a partial unique index on ``mission_tasks.assigned_drone_uuid`` over the
holding states (ASSIGNED, IN_PROGRESS). It backs the row locks in
app/services/assignment.py: even if two commits race, or a future code path
skips the lock, the database refuses a second held task for one aircraft.

Additive only. Approved target: ``nidar_gcs_test`` (not the bench database).

Revision ID: 0004_one_task_per_aircraft
Revises: 0003_mission_tasks
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import context, op

revision: str = "0004_one_task_per_aircraft"
down_revision: str | None = "0003_mission_tasks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NAME = "uq_mission_tasks_one_held_per_drone"
_WHERE = "assigned_drone_uuid IS NOT NULL AND state IN ('ASSIGNED', 'IN_PROGRESS')"


def upgrade() -> None:
    if not context.is_offline_mode():
        existing = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("mission_tasks")}
        if _NAME in existing:
            return
    op.create_index(_NAME, "mission_tasks", ["assigned_drone_uuid"], unique=True,
                    postgresql_where=sa.text(_WHERE))


def downgrade() -> None:
    op.drop_index(_NAME, table_name="mission_tasks")
