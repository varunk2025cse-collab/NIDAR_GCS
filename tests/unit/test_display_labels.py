"""Display wording found in the 2026-12-23 real-backend click-through.

- A record made by an airframe that has left the configured fleet keeps its
  name (display only), while the strict lookup that dispatch and companion
  checks rely on still says "not in this fleet".
- Mission time alerts read as minutes and hours, not raw seconds.
"""

from __future__ import annotations

import uuid

from app.services.fleet_manager import FleetManager
from app.services.safety_engine import duration_words


def _fleet(configured: dict[str, uuid.UUID], recorded: dict[uuid.UUID, str]) -> FleetManager:
    fleet = FleetManager.__new__(FleetManager)
    fleet._drone_uuids = dict(configured)
    fleet._recorded_labels = dict(recorded)
    return fleet


def test_label_names_a_recorded_aircraft_that_left_the_fleet() -> None:
    current, retired = uuid.uuid4(), uuid.uuid4()
    fleet = _fleet({"SYN-S1": current}, {current: "SYN-S1", retired: "D1"})

    assert fleet.drone_label_for_uuid(retired) == "D1"
    assert fleet.drone_label_for_uuid(current) == "SYN-S1"
    # The strict lookup is unchanged: a retired airframe is not in this fleet.
    assert fleet.drone_id_for_uuid(retired) is None
    assert fleet.drone_id_for_uuid(current) == "SYN-S1"


def test_label_is_none_when_nothing_is_recorded() -> None:
    fleet = _fleet({}, {})
    assert fleet.drone_label_for_uuid(None) is None
    assert fleet.drone_label_for_uuid(uuid.uuid4()) is None


def test_duration_words() -> None:
    assert duration_words(0) == "0 s"
    assert duration_words(45.4) == "45 s"
    assert duration_words(60) == "1 min"
    assert duration_words(250) == "4 min 10 s"
    assert duration_words(3600) == "1 h"
    assert duration_words(34665) == "9 h 37 min"
    assert duration_words(-5) == "0 s"
