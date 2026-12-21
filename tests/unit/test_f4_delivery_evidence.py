"""Stage F4: when an accepted release counts as a delivery (pure rules)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.services.delivery_release import PositionSample, ReleaseWindow, delivery_evidence

LAT, LON = 11.0420, 77.0620
WINDOW = ReleaseWindow(LAT, LON, 10.0, 3.0, 2.0, 0.5, 0.5)
AT = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)


def _sample(offset_s: float, north_m: float = 0.0, height: float | None = 10.0) -> PositionSample:
    return PositionSample(LAT + north_m / 111_195.0, LON, height, AT + timedelta(seconds=offset_s))


def _decide(before=None, after=None, accepted=AT):
    return delivery_evidence(WINDOW, accepted, before, after, 2.0)


def test_the_position_after_the_acceptance_is_preferred() -> None:
    verdict = _decide(before=_sample(-0.5), after=_sample(0.3, north_m=1.5))
    assert verdict.shown and verdict.evidence["position_source"] == "AFTER_ACCEPTANCE"
    assert verdict.evidence["distance_m"] == pytest.approx(1.5, abs=0.05)
    assert verdict.evidence["position_offset_s"] == 0.3


def test_the_position_the_release_was_decided_on_is_used_if_none_follows() -> None:
    verdict = _decide(before=_sample(-1.0))
    assert verdict.shown and verdict.evidence["position_source"] == "BEFORE_COMMAND"
    assert _decide(before=_sample(-1.0), after=_sample(30.0, north_m=200.0)).shown, (
        "where the aircraft is half a minute later says nothing about the release")


@pytest.mark.parametrize("after", [_sample(0.3, north_m=4.0), _sample(0.3, height=13.0),
                                   _sample(0.3, height=None)])
def test_a_later_position_elsewhere_is_not_overruled_by_the_earlier_one(after) -> None:
    assert not _decide(before=_sample(-0.5), after=after).shown


def test_missing_or_old_evidence_shows_nothing() -> None:
    assert not _decide().shown
    assert not _decide(before=_sample(-2.5)).shown
    assert not _decide(before=_sample(-0.5), accepted=None).shown, "acceptance time unknown"
    assert not _decide(after=_sample(0.3, north_m=float("nan"))).shown


def test_an_incomplete_stored_observation_is_no_position() -> None:
    full = {"position_at": AT.isoformat(), "latitude": LAT, "longitude": LON, "height_m": 10.0}
    assert PositionSample.from_observed(full) == _sample(0.0)
    for key in full:
        assert PositionSample.from_observed({**full, key: None}) is None
    assert PositionSample.from_observed(None) is None
