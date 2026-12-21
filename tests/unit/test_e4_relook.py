"""Stage E4: the pure re-look rules (app/services/relook.py). No I/O."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.config import SurvivorConfig
from app.core.geo import haversine_m
from app.services.relook import (
    DEFAULT_GEOMETRY,
    RelookPolicy,
    choose_relook_aircraft,
    new_sightings,
    pattern_altitude_m,
    verification_pattern,
)

LAT, LON = 10.004, 70.0005


def test_pattern_starts_at_the_fix_and_closes_on_the_first_corner() -> None:
    p = verification_pattern(LAT, LON, 20.0, 30.0)
    assert p.start == (LAT, LON)
    assert len(p.points) == 6 and p.points[1] == p.points[-1]
    for lat, lon in p.points[1:5]:
        assert haversine_m(LAT, LON, lat, lon) == pytest.approx(20.0 * 2 ** 0.5, rel=1e-3)
    assert p.path_m == pytest.approx(20.0 * 2 ** 0.5 + 4 * 40.0, rel=1e-3)
    assert p.poor_fix is False


@pytest.mark.parametrize(("accuracy", "half"), [(2.0, 10.0), (25.0, 25.0), (500.0, 60.0)])
def test_box_follows_the_uncertainty_within_limits(accuracy, half) -> None:
    assert verification_pattern(LAT, LON, accuracy, 30.0).half_side_m == half


def test_unknown_accuracy_is_the_worst_case_never_a_good_fix() -> None:
    p = verification_pattern(LAT, LON, None, 30.0)
    assert p.poor_fix is True and p.half_side_m == DEFAULT_GEOMETRY.max_half_side_m


def test_a_fix_worse_than_the_limit_is_a_poor_fix() -> None:
    assert verification_pattern(LAT, LON, 30.0, 30.0).poor_fix is False
    assert verification_pattern(LAT, LON, 30.1, 30.0).poor_fix is True


def test_altitude_lower_for_a_poor_fix_never_invented() -> None:
    assert pattern_altitude_m(30.0, False) == 30.0
    assert pattern_altitude_m(30.0, True) == 20.0
    assert pattern_altitude_m(18.0, True) == 15.0, "not below the minimum"
    assert pattern_altitude_m(12.0, True) == 12.0, "never above the search altitude"
    assert pattern_altitude_m(None, False) is None
    assert pattern_altitude_m(0.0, True) is None


def test_only_sightings_absent_at_creation_are_new() -> None:
    before = [["d1", "T1"]]
    assert new_sightings(before, [("d1", "T1")]) == []
    assert new_sightings(before, [("d1", "T1"), ("d2", "T9")]) == [("d2", "T9")]
    assert new_sightings([], [("d1", "T1")]) == [("d1", "T1")]


def _ranked(*uuids):
    return [SimpleNamespace(aircraft_id=f"SYN-{i}", drone_uuid=u) for i, u in enumerate(uuids)]


def test_an_aircraft_that_has_not_sighted_it_is_preferred() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    assert choose_relook_aircraft(_ranked(a, b), [str(a)]).drone_uuid == b


def test_the_best_ranked_is_kept_when_every_eligible_one_has_sighted_it() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    assert choose_relook_aircraft(_ranked(a, b), [str(a), str(b)]).drone_uuid == a


def test_no_eligible_aircraft_means_no_choice() -> None:
    assert choose_relook_aircraft([], ["x"]) is None


def test_attempt_timeout_and_report_grace() -> None:
    policy = RelookPolicy(timeout_s=900.0, grace_s=30.0)
    t0 = datetime(2026, 12, 20, tzinfo=UTC)
    assert not policy.timed_out(t0, t0 + timedelta(seconds=900))
    assert policy.timed_out(t0, t0 + timedelta(seconds=901))
    assert not policy.timed_out(None, t0), "no creation time: never 'timed out' by guess"
    assert not policy.grace_over(t0, t0 + timedelta(seconds=30))
    assert policy.grace_over(t0, t0 + timedelta(seconds=31))
    assert not policy.grace_over(None, t0)


def test_config_defaults_match_the_policy() -> None:
    config = SurvivorConfig()
    policy = RelookPolicy()
    assert (config.relook_max_attempts, config.relook_timeout_s, config.relook_grace_s) == (
        policy.max_attempts, policy.timeout_s, policy.grace_s)
