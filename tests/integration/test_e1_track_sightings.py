"""Stages E1-E3: track evidence, confirmation and duplicates, against real PostgreSQL + PostGIS.

Runs only with TEST_DATABASE_URL pointing at the throwaway integration
database (the conftest refuses nidar_gcs_test, the bench and production).

Every row here is labelled SYNTHETIC — INTEGRATION ONLY: the mission name,
the aircraft (SYN-*) and every detection id. Allowed in nidar_gcs_itest only
(user decision, 2026-12-20). No aircraft, link, camera or model is involved;
detections are handed straight to ``SurvivorManager.ingest_detection``, the
same call the validated ingest path makes.

What this proves that the unit tests cannot: the track fields survive the
round trip through the stored JSONB payload, and the survivor manager counts
sightings (and confirms) from what is actually in the database.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import SurvivorConfig
from app.core.enums import MissionState, OperatorRole, SurvivorState
from app.core.exceptions import ConflictError
from app.models.event import MissionEvent
from app.models.operator import Operator
from app.models.survivor import Survivor, SurvivorDetection, SurvivorObservation
from app.realtime.event_bus import EventBus
from app.services.event_service import EventService
from app.services.survivor_evidence import detection_confirmed
from app.services.survivor_manager import SurvivorManager
from tests.integration.test_orchestrator_lifecycle import NAME, _drone, _Fleet, _mission, _Video

pytestmark = pytest.mark.integration

LAT, LON = 10.0015, 70.0005
T0 = datetime.now(UTC) - timedelta(minutes=10)


def _build(engine):
    bus = EventBus()
    fleet = _Fleet()
    config = SurvivorConfig()
    manager = SurvivorManager(fleet, EventService(bus), bus,  # type: ignore[arg-type]
                              SimpleNamespace(survivor=config))  # type: ignore[arg-type]
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return SimpleNamespace(fleet=fleet, video=_Video(), manager=manager, factory=factory,
                           config=config)


async def _setup(h, drones=("SYN-S1", "SYN-S2")):
    async with h.factory() as s, s.begin():
        m = await _mission(s, state=MissionState.SEARCHING, name=NAME)
        for d in drones:
            await _drone(h, s, d, member_of=[m])
        return m.id


async def _detect(h, mid, drone, *, at_s, track, frames, accuracy=8.0, dlat=0.0):
    """One SYNTHETIC detection event, as the ingest path would hand it over."""
    event = {"schema_version": "2" if frames is not None else "1", "tracking_id": track,
             "track_frames": frames, "track_best_confidence": 0.9,
             "label": "SYNTHETIC — INTEGRATION ONLY"}
    async with h.factory() as s, s.begin():
        result = await h.manager.ingest_detection(
            s, mission_id=mid, drone_id=drone,
            external_detection_id=f"SYNTHETIC-{drone}-{uuid.uuid4().hex[:8]}",
            detected_at=T0 + timedelta(seconds=at_s), latitude=LAT + dlat, longitude=LON,
            confidence=0.9, estimated_accuracy_m=accuracy, payload={"event": event})
        return result.survivor.id


async def _survivor(h, sid):
    async with h.factory() as s:
        survivor = await s.get(Survivor, sid)
        return survivor, await h.manager.independent_sightings(s, survivor)


async def test_one_track_with_many_updates_is_one_sighting_and_never_confirms(engine) -> None:
    h = _build(engine)
    mid = await _setup(h)
    ids = {await _detect(h, mid, "SYN-S1", at_s=i * 20, track="SYN-S1-T000001", frames=3 + i)
           for i in range(6)}  # 100 s of updates from one continuous track
    assert len(ids) == 1, "every update attached to one survivor record"
    survivor, sightings = await _survivor(h, ids.pop())
    assert sightings == 1
    assert survivor.state is SurvivorState.VALIDATING, "one track is not corroboration"
    async with h.factory() as s:
        stored = (await s.execute(select(SurvivorDetection.payload).where(
            SurvivorDetection.survivor_id == survivor.id))).scalars().all()
    assert len(stored) == 6
    assert {p["event"]["tracking_id"] for p in stored} == {"SYN-S1-T000001"}
    assert sorted(p["event"]["track_frames"] for p in stored) == [3, 4, 5, 6, 7, 8]


async def test_a_second_aircrafts_track_confirms_a_well_located_survivor(engine) -> None:
    h = _build(engine)
    mid = await _setup(h)
    first = await _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=4)
    second = await _detect(h, mid, "SYN-S2", at_s=5, track="SYN-S2-T000001", frames=3,
                           dlat=0.00005)  # ~5 m away: the same person
    assert first == second, "duplicate suppressed across aircraft"
    survivor, sightings = await _survivor(h, first)
    assert sightings == 2
    assert survivor.observation_count == 2, "each sighting fused exactly once"
    assert survivor.state is SurvivorState.PENDING_DELIVERY


async def test_detections_without_track_evidence_are_kept_but_never_count(engine) -> None:
    h = _build(engine)
    mid = await _setup(h)
    sid = await _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=None)
    await _detect(h, mid, "SYN-S2", at_s=5, track=None, frames=None)
    await _detect(h, mid, "SYN-S1", at_s=60, track="SYN-S1-T000002", frames=1)
    survivor, sightings = await _survivor(h, sid)
    assert survivor.observation_count == 3, "kept as evidence of a detection"
    assert sightings == 0, "unknown track evidence is not a sighting"
    assert survivor.state is SurvivorState.VALIDATING


async def test_two_tracks_on_one_aircraft_count_only_a_revisit_apart(engine) -> None:
    h = _build(engine)
    mid = await _setup(h, drones=("SYN-S1",))
    sid = await _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=3)
    await _detect(h, mid, "SYN-S1", at_s=4, track="SYN-S1-T000002", frames=3)  # split track
    survivor, sightings = await _survivor(h, sid)
    assert sightings == 1 and survivor.state is SurvivorState.VALIDATING
    gap = h.config.independent_observation_gap_s
    await _detect(h, mid, "SYN-S1", at_s=gap + 1, track="SYN-S1-T000009", frames=3)
    survivor, sightings = await _survivor(h, sid)
    assert sightings == 2 and survivor.state is SurvivorState.PENDING_DELIVERY


async def test_two_poorly_located_tracks_do_not_confirm(engine) -> None:
    """Regression: each sighting used to be fused twice, so two 50 m fixes
    came out at 28.9 m -- under the 30 m limit -- and confirmed."""
    h = _build(engine)
    mid = await _setup(h)
    assert h.config.max_auto_confirm_accuracy_m == 30.0
    sid = await _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=5,
                        accuracy=50.0)
    await _detect(h, mid, "SYN-S2", at_s=5, track="SYN-S2-T000001", frames=5, accuracy=50.0)
    survivor, sightings = await _survivor(h, sid)
    assert sightings == 2
    assert survivor.observation_count == 2
    assert survivor.location_accuracy_m == pytest.approx(50.0 / 2 ** 0.5, rel=1e-6)
    assert survivor.state is SurvivorState.VALIDATING


# ---------------------------------------------------------------------------
# Stage E2: per-track fusion, recorded confirmation evidence, ADMIN corrections
# ---------------------------------------------------------------------------
async def test_many_updates_of_one_track_cannot_buy_a_confirmation(engine) -> None:
    """Fused per frame, four updates of one 45 m track plus one 45 m track from
    another aircraft came out at 20 m and confirmed; per track it is 31.8 m."""
    h = _build(engine)
    mid = await _setup(h)
    sid = None
    for i in range(4):
        sid = await _detect(h, mid, "SYN-S1", at_s=i * 10, track="SYN-S1-T000001",
                            frames=3 + i, accuracy=45.0)
    survivor, _ = await _survivor(h, sid)
    assert survivor.location_accuracy_m == pytest.approx(45.0), "one track: its best frame"
    await _detect(h, mid, "SYN-S2", at_s=5, track="SYN-S2-T000001", frames=3, accuracy=45.0)
    survivor, sightings = await _survivor(h, sid)
    assert sightings == 2 and survivor.observation_count == 5
    assert survivor.location_accuracy_m == pytest.approx(45.0 / 2 ** 0.5)
    assert survivor.state is SurvivorState.VALIDATING, "31.8 m is worse than the 30 m limit"


async def test_confirmation_records_the_sightings_and_the_policy(engine) -> None:
    h = _build(engine)
    mid = await _setup(h)
    sid = await _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=4)
    await _detect(h, mid, "SYN-S1", at_s=8, track="SYN-S1-T000001", frames=6)
    await _detect(h, mid, "SYN-S2", at_s=5, track="SYN-S2-T000001", frames=3)
    survivor, _ = await _survivor(h, sid)
    assert survivor.state is SurvivorState.PENDING_DELIVERY
    async with h.factory() as s:
        (event,) = (await s.execute(select(MissionEvent).where(
            MissionEvent.survivor_id == sid,
            MissionEvent.event_type == "SURVIVOR_CONFIRMED"))).scalars().all()
        detections = (await s.execute(select(SurvivorDetection.external_detection_id).where(
            SurvivorDetection.survivor_id == sid))).scalars().all()
        verdict = await detection_confirmed(s, sid, mid)
    assert event.operator_id is None
    evidence = event.data["evidence"]
    assert evidence["policy_version"] == "E2-confirmation-1"
    assert evidence["route"] == "CORROBORATED"
    assert (evidence["independent_sightings"], evidence["required_sightings"]) == (2, 2)
    assert evidence["location_accuracy_m"] <= evidence["max_accuracy_m"] == 30.0
    tracks = {s_["track"]: s_ for s_ in evidence["sightings"]}
    assert set(tracks) == {"SYN-S1-T000001", "SYN-S2-T000001"}
    assert len(tracks["SYN-S1-T000001"]["detection_ids"]) == 2, "both updates of the track"
    assert sorted(i for t in tracks.values() for i in t["detection_ids"]) == sorted(detections)
    assert verdict.valid and verdict.code == "DETECTION_EVIDENCE"


async def test_an_administrator_confirmation_is_never_detection_evidence(engine) -> None:
    h = _build(engine)
    mid = await _setup(h)
    sid = await _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=4)
    async with h.factory() as s, s.begin():
        admin = Operator(username=f"synthetic-itest-admin-{uuid.uuid4().hex[:6]}",
                         full_name="SYNTHETIC — INTEGRATION ONLY",
                         password_hash="!synthetic-no-login", role=OperatorRole.ADMIN)
        s.add(admin)
        await s.flush()
        survivor = await s.get(Survivor, sid)
        assert survivor.state is SurvivorState.VALIDATING
        await h.manager.confirm_manually(s, survivor, admin.id, "SYNTHETIC — INTEGRATION ONLY")
    async with h.factory() as s:
        survivor = await s.get(Survivor, sid)
        verdict = await detection_confirmed(s, sid, mid)
    assert survivor.state is SurvivorState.PENDING_DELIVERY
    assert not verdict.valid and verdict.code == "CONFIRMED_BY_OPERATOR", \
        "no delivery can be created from an administrator's confirmation"


# ---------------------------------------------------------------------------
# Stage E3: duplicate suppression under concurrency; ADMIN merges are records
# ---------------------------------------------------------------------------
def _race(h):
    """Make two concurrent ingests reach the duplicate check together: each
    waits (briefly) at it for the other. Without per-mission serialisation
    both then search before either has created a record."""
    arrivals = {"n": 0}
    both_here = asyncio.Event()
    real = h.manager._find_duplicate

    async def find(*args, **kwargs):
        arrivals["n"] += 1
        if arrivals["n"] >= 2:
            both_here.set()
        with contextlib.suppress(TimeoutError):  # serialised: the other cannot arrive
            await asyncio.wait_for(both_here.wait(), timeout=0.5)
        return await real(*args, **kwargs)

    h.manager._find_duplicate = find


async def _survivors(h, mid):
    async with h.factory() as s:
        return list((await s.execute(select(Survivor).where(
            Survivor.mission_id == mid).order_by(Survivor.survivor_code))).scalars().all())


async def test_two_aircraft_reporting_one_person_at_once_make_one_record(engine) -> None:
    h = _build(engine)
    mid = await _setup(h)
    _race(h)
    ids = await asyncio.gather(
        _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=4),
        _detect(h, mid, "SYN-S2", at_s=0, track="SYN-S2-T000001", frames=4, dlat=0.00004))
    assert ids[0] == ids[1], "the second ingest found the first one's record"
    (survivor,) = await _survivors(h, mid)
    assert survivor.observation_count == 2
    assert survivor.state is SurvivorState.PENDING_DELIVERY, "two aircraft, two sightings"


async def test_two_people_reported_at_once_get_distinct_codes(engine) -> None:
    h = _build(engine)
    mid = await _setup(h)
    _race(h)
    await asyncio.gather(
        _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=4),
        _detect(h, mid, "SYN-S2", at_s=0, track="SYN-S2-T000001", frames=4, dlat=0.01))
    assert [s.survivor_code for s in await _survivors(h, mid)] == ["S001", "S002"]


async def _admin(h):
    async with h.factory() as s, s.begin():
        admin = Operator(username=f"synthetic-itest-admin-{uuid.uuid4().hex[:6]}",
                         full_name="SYNTHETIC — INTEGRATION ONLY",
                         password_hash="!synthetic-no-login", role=OperatorRole.ADMIN)
        s.add(admin)
        await s.flush()
        return admin.id


async def test_an_admin_merge_keeps_the_history_but_is_never_evidence(engine) -> None:
    h = _build(engine)
    mid = await _setup(h)
    primary_id = await _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=4)
    other_id = await _detect(h, mid, "SYN-S2", at_s=5, track="SYN-S2-T000001", frames=4,
                             dlat=0.01)  # ~1.1 km away: a separate record
    assert primary_id != other_id
    before, _ = await _survivor(h, primary_id)
    admin = await _admin(h)
    async with h.factory() as s, s.begin():
        await h.manager.mark_duplicate(s, await s.get(Survivor, other_id),
                                       await s.get(Survivor, primary_id), admin)

    primary, sightings = await _survivor(h, primary_id)
    assert sightings == 1, "the merged aircraft's track does not count"
    assert primary.state is SurvivorState.VALIDATING, "a merge never confirms"
    assert primary.observation_count == before.observation_count == 1
    assert primary.location_accuracy_m == before.location_accuracy_m
    async with h.factory() as s:
        merged, _ = await _survivor(h, other_id)
        detections = (await s.execute(select(SurvivorDetection).where(
            SurvivorDetection.survivor_id == primary_id))).scalars().all()
        observations = (await s.execute(select(SurvivorObservation).where(
            SurvivorObservation.survivor_id == primary_id))).scalars().all()
        (event,) = (await s.execute(select(MissionEvent).where(
            MissionEvent.survivor_id == other_id,
            MissionEvent.data["to_state"].astext == "DUPLICATE"))).scalars().all()
    assert merged.state is SurvivorState.DUPLICATE and merged.duplicate_of_id == primary_id
    assert len(detections) == 2, "history moved onto the primary record"
    assert sum(1 for d in detections if d.payload.get("merged")) == 1
    assert sorted(o.observation_type for o in observations) == ["DETECTION", "MERGED"]
    assert event.operator_id == admin
    assert event.data["evidence"]["counts_as_evidence"] is False

    # A later, real sighting by another aircraft is fused without the merged one.
    await _detect(h, mid, "SYN-S2", at_s=60, track="SYN-S2-T000002", frames=3,
                  dlat=0.00003)
    primary, sightings = await _survivor(h, primary_id)
    assert primary.observation_count == 2 and sightings == 2
    assert primary.state is SurvivorState.PENDING_DELIVERY


async def test_merging_into_a_closed_record_is_refused(engine) -> None:
    h = _build(engine)
    mid = await _setup(h)
    a = await _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=4)
    b = await _detect(h, mid, "SYN-S2", at_s=0, track="SYN-S2-T000001", frames=4, dlat=0.01)
    c = await _detect(h, mid, "SYN-S1", at_s=40, track="SYN-S1-T000002", frames=4,
                      dlat=0.02)
    admin = await _admin(h)
    async with h.factory() as s, s.begin():
        await h.manager.mark_duplicate(s, await s.get(Survivor, b), await s.get(Survivor, a),
                                       admin)
    async with h.factory() as s:
        with pytest.raises(ConflictError):
            await h.manager.mark_duplicate(s, await s.get(Survivor, c),
                                           await s.get(Survivor, b), admin)
        with pytest.raises(ConflictError):
            await h.manager.mark_duplicate(s, await s.get(Survivor, a),
                                           await s.get(Survivor, a), admin)


# ---------------------------------------------- remediation R-1: late reports
async def test_a_late_buffered_report_never_moves_the_record_back_in_time(engine) -> None:
    """A buffered report delivered late (captured 10 min before the record's
    first sighting) joins the record without pulling last_observed_at back, so
    the next live sighting of the same person still finds it."""
    h = _build(engine)
    mid = await _setup(h)
    first = await _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=4)
    late = await _detect(h, mid, "SYN-S2", at_s=-600, track="SYN-S2-T000001", frames=4)
    assert late == first, "the late report is the same person, inside the window"
    survivor, _ = await _survivor(h, first)
    assert survivor.last_observed_at == T0, "the late report did not move it back"
    assert survivor.first_detected_at == T0 - timedelta(seconds=600), "the span widened"
    live = await _detect(h, mid, "SYN-S1", at_s=600, track="SYN-S1-T000009", frames=4)
    assert live == first, "the live sighting 10 min after the last one still matches"
    (survivor,) = await _survivors(h, mid)
    assert survivor.last_observed_at == T0 + timedelta(seconds=600)


async def test_the_duplicate_window_applies_before_the_first_sighting_too(engine) -> None:
    """A late report captured longer than the window before the record's first
    sighting is not merged into it: the window bounds both ends of the span."""
    h = _build(engine)
    mid = await _setup(h)
    first = await _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=4)
    window = h.config.duplicate_window_s
    late = await _detect(h, mid, "SYN-S2", at_s=-(window + 60), track="SYN-S2-T000001",
                         frames=4)
    assert late != first
    assert [s.survivor_code for s in await _survivors(h, mid)] == ["S001", "S002"]
