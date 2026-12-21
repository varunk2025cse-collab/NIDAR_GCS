"""Deterministic aircraft selection and assignment commitment (Stage D, D2).

Two separate steps, so a recommendation can never be mistaken for a decision:

1. :func:`select_aircraft_for_task` -- pure. Evaluates eligibility for every
   candidate, drops every ineligible one, ranks the rest and explains the
   result. It writes nothing. ``AssignmentService.preview`` wraps it with the
   database reads and is what the read-only API serves.
2. :meth:`AssignmentService.commit` -- writes. Locks the task and the aircraft
   rows, refuses a stale or mismatched recommendation, re-evaluates
   eligibility from fresh evidence, then assigns through ``TaskService`` (the
   only writer of task state). A partial unique index guarantees that an
   aircraft holds at most one task even if two commits race.

Committing an assignment records who owns the work. It never commands an
aircraft: flying the task goes through the existing execution-gated services
(phase D3+), which refuse every aircraft action in this build.

Ranking policy (lexicographic -- the evidence does not support a weighted
score with meaningful precision, so none is invented):

0. **Free first** (Stage D4). An aircraft with no other open work ranks before
   one that would take the task as queued follow-on work.
1. **Role fit.** An aircraft whose only capability is the one the task needs
   ranks before a multi-role aircraft, which stays free for the scarcer work.
2. **Distance** from the aircraft to the task's first point, in 50 m buckets
   so that GPS jitter cannot flip a decision. Unknown distance ranks after any
   known distance; it is never zero.
3. **Battery**, higher first, in 5 % buckets. Unknown ranks last.
4. **drone_id**, ascending: the configured, unique, stable identifier. Names
   and callsigns are never read.

Hysteresis: if the task already has an eligible owner, it keeps the task unless
a challenger has a better role fit or is at least ``hysteresis_m`` closer.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import TaskState, TaskType
from app.core.exceptions import NotFoundError
from app.models.drone import Drone
from app.models.mission_task import MissionTask
from app.services.decision_log import Decision, DecisionKind, Outcome, Provenance, record_decision
from app.services.eligibility import (
    REQUIRED_CAPABILITY,
    AircraftEligibility,
    AircraftFacts,
    Capability,
    CommitmentStatus,
    EligibilityPolicy,
    LogicalRole,
    TaskFacts,
    commitment_status,
    distance_m,
    evaluate_eligibility,
    summarise_blockers,
)
from app.services.eligibility_facts import EligibilityFactsReader, task_facts
from app.services.task_service import TaskService

POLICY_VERSION = "D4-assignment-1"

#: Task states from which an assignment may be committed.
ASSIGNABLE_STATES = frozenset({TaskState.ELIGIBILITY_CHECK, TaskState.REASSIGNED})


@dataclass(frozen=True, slots=True)
class RankingPolicy:
    distance_bucket_m: float = 50.0
    battery_bucket_pct: float = 5.0
    hysteresis_m: float = 150.0
    version: str = POLICY_VERSION


@dataclass(frozen=True, slots=True)
class RankedCandidate:
    aircraft_id: str
    drone_uuid: uuid.UUID | None
    rank: int
    role: LogicalRole
    role_fit: int
    distance_m: float | None
    battery_pct: float | None
    key: tuple[Any, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "aircraft_id": self.aircraft_id,
            "rank": self.rank,
            "role": str(self.role),
            "role_fit": self.role_fit,
            "distance_m": round(self.distance_m, 1) if self.distance_m is not None else None,
            "battery_pct": self.battery_pct,
            "criteria": ["free_first", "role_fit", "distance_bucket", "battery_bucket",
                         "drone_id"],
            "key": list(self.key),
        }


@dataclass(frozen=True, slots=True)
class AssignmentRecommendation:
    """A recommendation. ``committed`` is always False: it is not a decision."""

    mission_id: uuid.UUID
    task_id: uuid.UUID
    task_type: TaskType
    selected_aircraft_id: str | None
    selected_drone_uuid: uuid.UUID | None
    ranking: tuple[RankedCandidate, ...]
    candidates: tuple[AircraftEligibility, ...]
    explanation: str
    evaluated_at: datetime
    policy_version: str
    eligibility_policy_version: str
    committed: bool = False
    #: Stage D4: the evaluation allowed queued follow-on work (mission in
    #: flight). The commit re-evaluates under the same rule.
    follow_on_allowed: bool = False

    @property
    def rejected(self) -> tuple[AircraftEligibility, ...]:
        return tuple(c for c in self.candidates if not c.eligible)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": "RECOMMENDATION",
            "committed": False,
            "mission_id": str(self.mission_id),
            "task_id": str(self.task_id),
            "task_type": str(self.task_type),
            "selected_aircraft_id": self.selected_aircraft_id,
            "ranking": [r.as_dict() for r in self.ranking],
            "candidates": [c.as_dict() for c in self.candidates],
            "rejected": [{"aircraft_id": c.aircraft_id, "blockers": list(c.blockers)}
                         for c in self.rejected],
            "blocker_summary": summarise_blockers(list(self.rejected)),
            "explanation": self.explanation,
            "evaluated_at": self.evaluated_at.isoformat(),
            "policy_version": self.policy_version,
            "eligibility_policy_version": self.eligibility_policy_version,
            "follow_on_allowed": self.follow_on_allowed,
        }


@dataclass(frozen=True, slots=True)
class AssignmentOutcome:
    committed: bool
    code: str
    message: str
    task: MissionTask


# ---------------------------------------------------------------------------
# pure selection
# ---------------------------------------------------------------------------
def _role_fit(task_type: TaskType, role: LogicalRole) -> int:
    need = REQUIRED_CAPABILITY.get(task_type)
    if need is None:
        return 0
    exact = LogicalRole.SEARCH if need is Capability.SEARCH else LogicalRole.DELIVERY
    return 0 if role is exact else 1


def _bucket(value: float, size: float) -> int:
    return int(value // size)


def rank_key(
    task: TaskFacts, facts: AircraftFacts, result: AircraftEligibility, policy: RankingPolicy,
) -> tuple[tuple[Any, ...], int, float | None]:
    busy = 0 if result.evidence.get("commitment_status") in (None, "FREE") else 1
    fit = _role_fit(task.task_type, result.role)
    dist = (distance_m(facts.position, task.target)
            if facts.position is not None and task.target is not None else None)
    dist_part = (0, _bucket(dist, policy.distance_bucket_m)) if dist is not None else (1, 0)
    pct = facts.battery_pct
    batt_part = (0, -_bucket(pct, policy.battery_bucket_pct)) if pct is not None else (1, 0)
    return (busy, fit, *dist_part, *batt_part, facts.drone_id), fit, dist


def select_aircraft_for_task(
    task: TaskFacts,
    candidates: Sequence[AircraftFacts],
    policy: EligibilityPolicy,
    *,
    mission_id: uuid.UUID,
    evaluated_at: datetime,
    ranking: RankingPolicy | None = None,
    incumbent: uuid.UUID | None = None,
    allow_follow_on: bool = False,
) -> AssignmentRecommendation:
    """``incumbent`` defaults to the task's current owner. The orchestrator
    passes the approved plan's sector owner, so hysteresis keeps the plan
    unless a challenger is clearly better (or the owner is ineligible)."""
    ranking = ranking or RankingPolicy()
    task = replace(task, allow_follow_on=allow_follow_on)
    incumbent = incumbent if incumbent is not None else task.assigned_drone_uuid
    ids = [c.drone_id for c in candidates]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate candidate aircraft")
    ordered = sorted(candidates, key=lambda c: c.drone_id)
    results = [evaluate_eligibility(task, c, policy, mission_id=mission_id,
                                    evaluated_at=evaluated_at) for c in ordered]

    scored = []
    for facts, result in zip(ordered, results, strict=True):
        if not result.eligible:
            continue  # eligibility is a hard gate; ranking never sees a blocker
        key, fit, dist = rank_key(task, facts, result, ranking)
        scored.append((key, facts, result, fit, dist))
    scored.sort(key=lambda s: s[0])
    ranked = tuple(
        RankedCandidate(aircraft_id=f.drone_id, drone_uuid=f.drone_uuid, rank=i + 1,
                        role=r.role, role_fit=fit, distance_m=dist,
                        battery_pct=f.battery_pct, key=key)
        for i, (key, f, r, fit, dist) in enumerate(scored)
    )

    selected: RankedCandidate | None = ranked[0] if ranked else None
    if not ranked:
        summary = summarise_blockers(results)
        explanation = ("No eligible aircraft" + (": " + ", ".join(
            f"{code} x{n}" for code, n in summary.items()) if summary else
            ": no candidates in the mission"))
    else:
        explanation = _explain(ranked)
        owner = next((r for r in ranked if incumbent is not None
                      and r.drone_uuid == incumbent), None)
        if owner is not None and owner is not ranked[0]:
            top = ranked[0]
            closer = (owner.distance_m is not None and top.distance_m is not None
                      and owner.distance_m - top.distance_m >= ranking.hysteresis_m)
            if top.role_fit < owner.role_fit or closer:
                explanation += (f"; {top.aircraft_id} replaces current owner "
                                f"{owner.aircraft_id} (beyond hysteresis)")
            else:
                selected = owner
                explanation = (f"Current owner {owner.aircraft_id} kept: no challenger "
                               f"better by role fit or by {ranking.hysteresis_m:.0f} m")

    return AssignmentRecommendation(
        mission_id=mission_id,
        task_id=task.task_id,
        task_type=task.task_type,
        selected_aircraft_id=selected.aircraft_id if selected else None,
        selected_drone_uuid=selected.drone_uuid if selected else None,
        ranking=ranked,
        candidates=tuple(results),
        explanation=explanation,
        evaluated_at=evaluated_at,
        policy_version=ranking.version,
        eligibility_policy_version=policy.version,
        follow_on_allowed=allow_follow_on,
    )


def _explain(ranked: tuple[RankedCandidate, ...]) -> str:
    top = ranked[0]
    if len(ranked) == 1:
        return f"{top.aircraft_id} is the only eligible aircraft"
    second = ranked[1]
    # key = (busy, role_fit, distance_known, distance_bucket, battery_known,
    #        battery_bucket, drone_id)
    for part, name in ((slice(0, 1), "free-first"), (slice(1, 2), "role fit"),
                       (slice(2, 4), "distance"), (slice(4, 6), "battery")):
        if top.key[part] != second.key[part]:
            return f"{top.aircraft_id} ranked first of {len(ranked)} eligible on {name}"
    return (f"{top.aircraft_id} ranked first of {len(ranked)} eligible; tie broken by "
            "drone_id")


# ---------------------------------------------------------------------------
# database-backed preview and commit
# ---------------------------------------------------------------------------
class AssignmentService:
    def __init__(
        self,
        tasks: TaskService,
        facts: EligibilityFactsReader,
        events: Any,
        policy_factory: Callable[[], EligibilityPolicy],
        *,
        ranking: RankingPolicy | None = None,
        max_evaluation_age_s: float = 5.0,
        provenance: Provenance = Provenance.LIVE,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._tasks = tasks
        self._facts = facts
        self._events = events
        self._policy_factory = policy_factory
        self._ranking = ranking or RankingPolicy()
        self._max_age_s = max_evaluation_age_s
        self._provenance = provenance
        self._clock = clock or (lambda: datetime.now(UTC))

    async def _load_task(
        self, session: AsyncSession, task_id: uuid.UUID, *, lock: bool,
    ) -> MissionTask:
        stmt = select(MissionTask).where(MissionTask.id == task_id)
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        task = (await session.execute(stmt)).scalars().first()
        if task is None:
            raise NotFoundError("Task not found", details={"task_id": str(task_id)})
        return task

    async def preview(
        self, session: AsyncSession, mission_id: uuid.UUID, task_id: uuid.UUID,
        *, incumbent: uuid.UUID | None = None, allow_follow_on: bool = False,
    ) -> AssignmentRecommendation:
        """Read-only: evaluates and ranks, writes nothing, commits nothing."""
        task = await self._load_task(session, task_id, lock=False)
        if task.mission_id != mission_id:
            raise NotFoundError("Task not found in this mission",
                                details={"task_id": str(task_id)})
        facts = await task_facts(session, task)
        ids = await self._facts.candidate_ids(session, mission_id)
        candidates = [await self._facts.aircraft_facts(session, i, mission_id) for i in ids]
        return select_aircraft_for_task(
            facts, candidates, self._policy_factory(), mission_id=mission_id,
            evaluated_at=self._clock(), ranking=self._ranking, incumbent=incumbent,
            allow_follow_on=allow_follow_on)

    async def recommend_for(
        self, session: AsyncSession, mission_id: uuid.UUID, task_id: uuid.UUID, drone_id: str,
        *, allow_follow_on: bool = False,
    ) -> AssignmentRecommendation:
        """Read-only: D2's verdict on one *requested* aircraft (operator request,
        verified handover). An ineligible aircraft yields no selection; the
        request can never override eligibility."""
        task = await self._load_task(session, task_id, lock=False)
        if task.mission_id != mission_id:
            raise NotFoundError("Task not found in this mission",
                                details={"task_id": str(task_id)})
        facts = await task_facts(session, task)
        aircraft = await self._facts.aircraft_facts(session, drone_id, mission_id)
        return select_aircraft_for_task(
            facts, [aircraft], self._policy_factory(), mission_id=mission_id,
            evaluated_at=self._clock(), ranking=self._ranking, incumbent=aircraft.drone_uuid,
            allow_follow_on=allow_follow_on)

    async def evaluate_for_sector(
        self, session: AsyncSession, mission_id: uuid.UUID, sector_id: uuid.UUID, drone_id: str,
    ) -> AircraftEligibility:
        """Read-only: D2 eligibility of one aircraft for a sector that has no
        task yet (planning). Same rules as for a task."""
        probe = SimpleNamespace(
            id=uuid.uuid4(), mission_id=mission_id, task_type=TaskType.SEARCH_SECTOR,
            state=TaskState.PENDING, sector_id=sector_id, survivor_id=None,
            assigned_drone_uuid=None, subject_drone_uuid=None)
        facts = await task_facts(session, probe)  # type: ignore[arg-type]
        aircraft = await self._facts.aircraft_facts(session, drone_id, mission_id)
        return evaluate_eligibility(facts, aircraft, self._policy_factory(),
                                    mission_id=mission_id, evaluated_at=self._clock())

    async def commit(
        self,
        session: AsyncSession,
        mission_id: uuid.UUID,
        recommendation: AssignmentRecommendation,
    ) -> AssignmentOutcome:
        """Commit a fresh recommendation inside the caller's transaction.

        Never raises for a refusal: every refusal is recorded as a decision and
        returned, so the caller can commit the explanation even though the
        assignment did not happen. A missing task raises NotFoundError.
        """
        task = await self._load_task(session, recommendation.task_id, lock=True)

        async def refuse(code: str, message: str, *, kind: DecisionKind,
                         outcome: Outcome, evidence: dict[str, Any] | None = None,
                         ) -> AssignmentOutcome:
            await self._decide(session, task, kind, outcome, message,
                               drone_id=recommendation.selected_aircraft_id,
                               evidence={"code": code, **(evidence or {})})
            return AssignmentOutcome(committed=False, code=code, message=message, task=task)

        if task.mission_id != mission_id or recommendation.mission_id != mission_id:
            return await refuse(
                "ASSIGNMENT_CROSS_MISSION",
                "The recommendation and the task belong to different missions",
                kind=DecisionKind.AIRCRAFT_REJECTED, outcome=Outcome.REJECTED)
        if recommendation.selected_drone_uuid is None:
            return await refuse(
                "NO_ELIGIBLE_AIRCRAFT", recommendation.explanation,
                kind=DecisionKind.ALLOCATION_BLOCKED, outcome=Outcome.BLOCKED,
                evidence={"blocker_summary": summarise_blockers(list(recommendation.rejected))})
        age = (self._clock() - recommendation.evaluated_at).total_seconds()
        if age > self._max_age_s or age < 0:
            return await refuse(
                "EVALUATION_STALE",
                f"The recommendation is {age:.1f} s old (limit {self._max_age_s:.0f} s)",
                kind=DecisionKind.AIRCRAFT_REJECTED, outcome=Outcome.REJECTED)
        if task.state not in ASSIGNABLE_STATES:
            return await refuse(
                "TASK_NOT_ASSIGNABLE",
                f"The task is {task.state}; an assignment needs ELIGIBILITY_CHECK or REASSIGNED",
                kind=DecisionKind.AIRCRAFT_REJECTED, outcome=Outcome.REJECTED)

        # Serialise every commit for this aircraft on its registry row.
        drone = (await session.execute(
            select(Drone).where(Drone.id == recommendation.selected_drone_uuid)
            .with_for_update())).scalars().first()
        if drone is None:
            return await refuse(
                "AIRCRAFT_NOT_REGISTERED", "The selected aircraft has no record",
                kind=DecisionKind.AIRCRAFT_REJECTED, outcome=Outcome.REJECTED)

        # Fresh evidence, judged again, now that the rows are locked.
        facts = replace(await task_facts(session, task),
                        allow_follow_on=recommendation.follow_on_allowed)
        aircraft = await self._facts.aircraft_facts(session, drone.drone_id, mission_id)
        policy = self._policy_factory()
        recheck = evaluate_eligibility(facts, aircraft, policy,
                                       mission_id=mission_id, evaluated_at=self._clock())
        if not recheck.eligible:
            return await refuse(
                "ELIGIBILITY_CHANGED",
                f"{drone.drone_id} is not eligible now: {', '.join(recheck.blockers)}",
                kind=DecisionKind.AIRCRAFT_REJECTED, outcome=Outcome.REJECTED,
                evidence={"blockers": list(recheck.blockers)})

        # Queue capacity was re-checked above under the aircraft row lock, so
        # two commits cannot both take its last queue slot.
        queued = commitment_status(facts, aircraft, policy) is CommitmentStatus.FOLLOW_ON
        to_state = TaskState.QUEUED if queued else TaskState.ASSIGNED
        verb = "queued on" if queued else "assigned to"
        try:
            async with session.begin_nested():
                await self._tasks.transition(
                    session, task, to_state,
                    reason=f"{verb} {drone.drone_id}: {recommendation.explanation}",
                    drone_uuid=drone.id, drone_id=drone.drone_id,
                    evidence={"policy_version": recommendation.policy_version,
                              "follow_on": queued})
                await session.flush()
        except IntegrityError:
            task = await self._load_task(session, recommendation.task_id, lock=False)
            return await refuse(
                "ASSIGNMENT_CONFLICT", f"{drone.drone_id} already holds another task",
                kind=DecisionKind.AIRCRAFT_REJECTED, outcome=Outcome.BLOCKED)

        for result in recommendation.candidates:
            await self._decide(
                session, task,
                DecisionKind.AIRCRAFT_ELIGIBILITY_EVALUATED if result.eligible
                else DecisionKind.AIRCRAFT_REJECTED,
                Outcome.APPLIED if result.eligible else Outcome.REJECTED,
                "eligible" if result.eligible else "not eligible: " + ", ".join(result.blockers),
                drone_id=result.aircraft_id,
                evidence={"blockers": list(result.blockers), "role": str(result.role),
                          "capabilities": result.capabilities,
                          "policy_version": result.policy_version,
                          "evaluated_at": result.evaluated_at.isoformat(),
                          "battery_pct": result.evidence.get("battery_pct"),
                          "connection_state": result.evidence.get("connection_state")})
        await self._decide(
            session, task, DecisionKind.AIRCRAFT_SELECTED, Outcome.APPLIED,
            recommendation.explanation, drone_id=drone.drone_id,
            evidence={"ranking": [r.as_dict() for r in recommendation.ranking],
                      "policy_version": recommendation.policy_version,
                      "eligibility_policy_version": recommendation.eligibility_policy_version})
        return AssignmentOutcome(committed=True, code="QUEUED" if queued else "ASSIGNED",
                                 message=f"Task {verb} {drone.drone_id}", task=task)

    async def _decide(
        self, session: AsyncSession, task: MissionTask, kind: DecisionKind, outcome: Outcome,
        reason: str, *, drone_id: str | None = None, evidence: dict[str, Any] | None = None,
    ) -> None:
        await record_decision(
            self._events, session, task.mission_id,
            Decision(kind=kind, outcome=outcome, reason=reason, drone_id=drone_id,
                     task_id=task.id, survivor_id=task.survivor_id, evidence=evidence or {}),
            provenance=self._provenance)
