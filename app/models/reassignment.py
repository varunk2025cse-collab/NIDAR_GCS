"""Sector reassignment proposals and their audit trail."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class SectorReassignment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One reassignment decision: trigger, evidence, checks, approval, outcome.

    ``record`` holds the full proposal (app/services/sector_reassignment.py
    ``Proposal.as_dict``) including its append-only audit list, so a GCS
    restart can show exactly what was decided and why.
    """

    __tablename__ = "sector_reassignments"
    __table_args__ = (
        Index("ix_sector_reassignments_mission_state", "mission_id", "state"),
    )

    proposal_code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    mission_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("missions.id", ondelete="CASCADE"), nullable=False
    )
    failed_drone_id: Mapped[str] = mapped_column(String(32), nullable=False)
    replacement_drone_id: Mapped[str | None] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    record: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
