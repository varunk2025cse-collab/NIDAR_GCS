"""Stage E5: the per-survivor evidence chain, against real PostgreSQL + PostGIS.

Runs only with TEST_DATABASE_URL pointing at the throwaway integration
database (the conftest refuses nidar_gcs_test, the bench and production).
Every row is SYNTHETIC — INTEGRATION ONLY (user decision, 2026-12-20).

What is proven: the chain is built from what is stored, read-only; it agrees
with the record the GCS acted on (the confirmation's own sightings and
detection ids); every detection is labelled with why it counts or not;
re-looks, merges, refused detections nearby and the timeline are complete;
an administrator confirmation is never shown as detection evidence.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.core.enums import SurvivorState
from app.models.event import MissionEvent
from app.models.survivor import Survivor
from app.services.survivor_evidence_chain import build_evidence_chain
from tests.integration.test_d4_failure_handling import _GatedCommands
from tests.integration.test_e1_track_sightings import (
    LAT,
    LON,
    T0,
    _admin,
    _build,
    _detect,
    _setup,
)
from tests.integration.test_e4_relook import _detect as _detect_now
from tests.integration.test_e4_relook import _flying_mission, _harness, _passes

pytestmark = pytest.mark.integration


async def _chain(h, sid):
    async with h.factory() as s:
        survivor = await s.get(Survivor, sid)
        events_before = (await s.execute(select(func.count()).select_from(MissionEvent)))\
            .scalar()
        chain = await build_evidence_chain(s, survivor, config=h.config, fleet=h.fleet,
                                           relook_max_attempts=2)
        events_after = (await s.execute(select(func.count()).select_from(MissionEvent)))\
            .scalar()
        assert not s.new and not s.dirty and not s.deleted, "read-only"
    assert events_after == events_before, "building the chain writes nothing"
    return chain


async def test_every_detection_is_labelled_and_what_is_missing_is_stated(engine) -> None:
    h = _build(engine)
    mid = await _setup(h, drones=("SYN-S1", "SYN-S2"))
    sid = await _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=3)
    await _detect(h, mid, "SYN-S1", at_s=2, track="SYN-S1-T000001", frames=5)   # same track
    await _detect(h, mid, "SYN-S1", at_s=6, track="SYN-S1-T000002", frames=3)   # split track
    await _detect(h, mid, "SYN-S2", at_s=8, track=None, frames=None)            # no track
    await _detect(h, mid, "SYN-S2", at_s=9, track="SYN-S2-T000001", frames=None)  # v1 message
    async with h.factory() as s, s.begin():  # refused at ingestion: never linked
        await h.manager.record_rejected_detection(
            s, mission_id=mid, drone_id="SYN-S2", external_detection_id="SYNTHETIC-REFUSED-1",
            detected_at=T0 + timedelta(seconds=10), latitude=LAT + 0.00005, longitude=LON,
            confidence=0.4, reason="SYNTHETIC — INTEGRATION ONLY: below minimum confidence",
            code="LOW_CONFIDENCE")

    chain = await _chain(h, sid)
    assert chain["state"] == "VALIDATING"
    codes = [d["code"] for d in chain["detections"]]
    assert codes == ["SIGHTING_START", "SAME_TRACK", "WITHIN_GAP", "NO_TRACK", "NO_FRAME_COUNT"]
    assert [d["status"] for d in chain["detections"]].count("COUNTED") == 2
    assert len(chain["sightings"]) == 1 and chain["sightings"][0]["drone_id"] == "SYN-S1"
    assert len(chain["sightings"][0]["detection_ids"]) == 2
    verdict = chain["verdict"]
    assert verdict["counted_sightings"] == 1 and verdict["sightings_required"] == 2
    assert verdict["missing"] == ["1 more counted sighting(s) (another aircraft, or a "
                                  "revisit after the gap)"]
    assert verdict["confirmation"] is None
    [refused] = chain["refused_nearby"]
    assert refused["external_detection_id"] == "SYNTHETIC-REFUSED-1"
    assert refused["distance_m"] < 10 and "minimum confidence" in refused["rejection_reason"]
    assert chain["policy"]["confirmation_policy_version"] == "E2-confirmation-1"
    async with h.factory() as s:  # the chain's count is the manager's count
        assert await h.manager.independent_sightings(s, await s.get(Survivor, sid)) == 1


async def test_chain_agrees_with_the_confirmation_the_gcs_recorded(engine) -> None:
    h = _build(engine)
    mid = await _setup(h)
    sid = await _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=4)
    await _detect(h, mid, "SYN-S2", at_s=5, track="SYN-S2-T000001", frames=3, dlat=0.00005)
    chain = await _chain(h, sid)
    confirmation = chain["verdict"]["confirmation"]
    assert confirmation["source"] == "DETECTION_EVIDENCE"
    recorded = confirmation["evidence"]["sightings"]
    assert [s["detection_ids"] for s in recorded] == [
        s["detection_ids"] for s in chain["sightings"]], "same sightings, same detection ids"
    assert chain["verdict"]["missing"] == [], "a closed record lacks nothing"
    states = [(e["from_state"], e["to_state"]) for e in chain["timeline"] if e["to_state"]]
    assert ("VALIDATING", "CONFIRMED") in states or ("DETECTED", "CONFIRMED") in states


async def test_admin_actions_are_shown_as_corrections_never_as_evidence(engine) -> None:
    h = _build(engine)
    mid = await _setup(h)
    primary = await _detect(h, mid, "SYN-S1", at_s=0, track="SYN-S1-T000001", frames=4)
    other = await _detect(h, mid, "SYN-S2", at_s=5, track="SYN-S2-T000001", frames=4,
                          dlat=0.01)  # ~1.1 km away: a separate record
    admin = await _admin(h)
    async with h.factory() as s, s.begin():
        await h.manager.mark_duplicate(s, await s.get(Survivor, other),
                                       await s.get(Survivor, primary), admin)
    async with h.factory() as s, s.begin():
        await h.manager.confirm_manually(s, await s.get(Survivor, primary), admin)

    chain = await _chain(h, primary)
    moved = [d for d in chain["detections"] if d["code"] == "MERGED"]
    assert len(moved) == 1 and moved[0]["drone_id"] == "SYN-S2"
    assert chain["verdict"]["counted_sightings"] == 1, "the merge added no sighting"
    assert [m["survivor_code"] for m in chain["merged_from"]] == [
        (await _code(h, other))]
    merge = [e for e in chain["timeline"] if e["to_state"] == "DUPLICATE"]
    assert merge and merge[0]["subject"] == await _code(h, other)
    assert merge[0]["evidence"]["counts_as_evidence"] is False
    confirmation = chain["verdict"]["confirmation"]
    assert confirmation["source"] == "OPERATOR" and str(confirmation["operator_id"]) == str(admin)

    secondary = await _chain(h, other)
    assert secondary["merged_into"]["survivor_code"] == await _code(h, primary)
    assert secondary["detections"] == [], "its detections moved; the history is on the primary"


async def test_relook_attempts_lost_and_reopening_are_in_the_chain(engine) -> None:
    h = _harness(engine, commands=_GatedCommands())
    mid = await _flying_mission(h)
    sid = await _detect_now(h, mid, "SYN-S1", track="SYN-S1-T000001")
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)
    await _passes(h, mid, 4)
    assert (await _state(h, sid)) is SurvivorState.LOST
    await _detect_now(h, mid, "SYN-S2", track="SYN-S2-T000001", dlat=0.00003)

    chain = await _chain(h, sid)
    [relook] = chain["relooks"]
    assert [(a["attempt"], a["outcome"]) for a in relook["attempts"]] == [
        (1, "NOT_FLOWN"), (2, "NOT_FLOWN")]
    assert relook["state"] == "CANCELLED" and relook["seen_by"] == ["SYN-S1"]
    transitions = [e["to_state"] for e in chain["timeline"]
                   if e["subject"] == chain["survivor_code"] and e["to_state"]]
    assert transitions[-4:] == ["LOST", "DETECTED", "CONFIRMED", "PENDING_DELIVERY"]
    assert "RELOOK_EXHAUSTED" in [e["code"] for e in chain["timeline"]]
    assert chain["verdict"]["confirmation"]["source"] == "DETECTION_EVIDENCE"
    assert chain["verdict"]["counted_sightings"] == 2


async def _code(h, sid):
    async with h.factory() as s:
        return (await s.get(Survivor, sid)).survivor_code


async def _state(h, sid):
    async with h.factory() as s:
        return (await s.get(Survivor, sid)).state
