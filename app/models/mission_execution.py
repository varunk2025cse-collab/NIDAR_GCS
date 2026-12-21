"""Durable mission-start execution journal (Stage D3 remediation, D-3).

An *execution* is one authorised mission-start attempt. Its *steps* are an
outbox: each external aircraft command is written here (DISPATCHING) and
committed **before** it is sent, and its outcome is written and committed
after. A step left in DISPATCHING by a crash or a failed write is therefore
visible as an uncertain operation, never silently rolled back.

The idempotency key of a step is the key the command service stores with the
command record, so an uncertain step can be reconciled from that record.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.enums import ExecutionState, ExecutionStepState
from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class MissionExecution(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "mission_executions"
    __table_args__ = (
        # One active (PREPARED / DISPATCHING) execution per mission: a second,
        # concurrent start -- in this or another process -- is refused.
        Index(
            "uq_mission_executions_one_active",
            "mission_id",
            unique=True,
            postgresql_where=text("state IN ('PREPARED', 'DISPATCHING')"),
        ),
    )

    mission_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("missions.id", ondelete="CASCADE"), nullable=False
    )
    state: Mapped[ExecutionState] = mapped_column(
        SAEnum(ExecutionState, name="execution_state", native_enum=False, length=16),
        nullable=False,
    )
    #: Stable token used in every step's idempotency key.
    run_token: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    phase: Mapped[str | None] = mapped_column(String(32))
    started_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    detail: Mapped[str | None] = mapped_column(String(512))
    state_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)


class MissionExecutionStep(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "mission_execution_steps"
    __table_args__ = (Index("ix_mission_execution_steps_execution", "execution_id"),)

    execution_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("mission_executions.id", ondelete="CASCADE"),
        nullable=False,
    )
    mission_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("missions.id", ondelete="CASCADE"), nullable=False
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    phase: Mapped[str] = mapped_column(String(32), nullable=False)
    drone_id: Mapped[str] = mapped_column(String(32), nullable=False)
    command_type: Mapped[str] = mapped_column(String(32), nullable=False)
    #: Unique: the same step can never be journalled (or dispatched) twice.
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    state: Mapped[ExecutionStepState] = mapped_column(
        SAEnum(ExecutionStepState, name="execution_step_state", native_enum=False, length=16),
        nullable=False,
    )
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
