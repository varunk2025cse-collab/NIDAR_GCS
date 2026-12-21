"""Orchestrator tasks: one unit of work the orchestrator hands to an aircraft.

A task sits under the mission state machine (``Mission.state``); it never
replaces it. Each task type references exactly the record it works on:

* SEARCH_SECTOR         -> ``sector_id``
* VERIFY_DETECTION      -> ``survivor_id``
* DELIVER_SURVIVOR_KIT  -> ``survivor_id`` (``delivery_task_id`` once Stage F
  creates the delivery record)
* RECOVER_AIRCRAFT      -> ``subject_drone_uuid`` (the aircraft to recover)
* REASSIGN_TASK         -> ``parent_task_id`` + ``subject_drone_uuid`` (the
  task whose owner was lost, and that owner)

``state`` changes only through app/services/task_service.py, which validates
against ``TASK_TRANSITIONS`` and records each change on the mission timeline.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.enums import TaskState, TaskType
from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

_OPEN = "state NOT IN ('COMPLETED', 'CANCELLED')"
_HELD = "state IN ('ASSIGNED', 'IN_PROGRESS')"


class MissionTask(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "mission_tasks"
    __table_args__ = (
        Index("ix_mission_tasks_mission_state", "mission_id", "state"),
        # At most one open task per sector, and one open task of each type
        # per survivor: the orchestrator can never double-book the same work.
        Index(
            "uq_mission_tasks_open_sector",
            "sector_id",
            unique=True,
            postgresql_where=text(f"sector_id IS NOT NULL AND {_OPEN}"),
        ),
        Index(
            "uq_mission_tasks_open_survivor_type",
            "survivor_id",
            "task_type",
            unique=True,
            postgresql_where=text(f"survivor_id IS NOT NULL AND {_OPEN}"),
        ),
        # An aircraft holds at most one task at a time (migration 0004). This
        # is the database backstop behind the row locks in assignment.commit:
        # two racing commits for the same aircraft cannot both succeed.
        Index(
            "uq_mission_tasks_one_held_per_drone",
            "assigned_drone_uuid",
            unique=True,
            postgresql_where=text(f"assigned_drone_uuid IS NOT NULL AND {_HELD}"),
        ),
    )

    mission_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("missions.id", ondelete="CASCADE"), nullable=False
    )
    task_type: Mapped[TaskType] = mapped_column(
        SAEnum(TaskType, name="task_type", native_enum=False, length=32), nullable=False
    )
    state: Mapped[TaskState] = mapped_column(
        SAEnum(TaskState, name="task_state", native_enum=False, length=32),
        nullable=False,
        default=TaskState.PENDING,
    )
    #: Higher is more urgent (same convention as SearchSector.priority).
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    #: SET NULL (migration 0005): deleting a re-planned sector keeps the
    #: task row and its cancellation history.
    sector_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("search_sectors.id", ondelete="SET NULL")
    )
    survivor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("survivors.id", ondelete="SET NULL")
    )
    delivery_task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("delivery_tasks.id", ondelete="SET NULL")
    )
    parent_task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("mission_tasks.id", ondelete="SET NULL")
    )
    subject_drone_uuid: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("drones.id", ondelete="SET NULL")
    )
    assigned_drone_uuid: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("drones.id", ondelete="SET NULL")
    )

    #: How many times the task went back to PENDING after BLOCKED or FAILED.
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    blocked_reason: Mapped[str | None] = mapped_column(String(256))
    state_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
