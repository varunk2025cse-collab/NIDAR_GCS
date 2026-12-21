"""The MAVSDK link must never transmit a command.

The pymavlink adapter refuses commands unless its SITL-only command link is
verified; the MAVSDK adapter had no equivalent, so a drone configured with
``link: mavsdk`` was protected by the service-level execution gate alone.
These tests pin the adapter-level refusal: every command method returns
NOT_SUPPORTED_ON_MAVSDK_LINK and no MAVSDK call is ever awaited.
"""

from __future__ import annotations

import warnings
from typing import Any

import pytest

from app.core.config import ConnectionConfig, DroneConfig, DroneRole
from app.drone.mavsdk_adapter import MavsdkDroneAdapter
from app.drone.types import GeofencePolygonSpec, MissionItemSpec


class _Plugin:
    """Every attribute is a MAVSDK call; awaiting one records a transmission."""

    def __init__(self, sent: list[str]) -> None:
        self._sent = sent

    def __getattr__(self, name: str) -> Any:
        def call(*_args: Any, **_kwargs: Any) -> Any:
            async def transmit() -> None:
                self._sent.append(name)

            return transmit()

        return call


class _System:
    def __init__(self, sent: list[str]) -> None:
        self.action = self.mission = self.geofence = _Plugin(sent)


@pytest.fixture
def adapter() -> tuple[MavsdkDroneAdapter, list[str]]:
    sent: list[str] = []
    a = MavsdkDroneAdapter(
        DroneConfig(drone_id="D1", name="Scout One", role=DroneRole.SCOUT, system_id=1,
                    connection_endpoint="udpin://0.0.0.0:14541", mavsdk_server_port=50051),
        ConnectionConfig(),
    )
    a._system = _System(sent)  # type: ignore[assignment]
    return a, sent


def _calls(a: MavsdkDroneAdapter) -> list[Any]:
    item = MissionItemSpec(latitude=11.0, longitude=77.0, relative_altitude_m=20.0)
    fence = GeofencePolygonSpec(points=[(11.0, 77.0), (11.0, 77.1), (11.1, 77.1)])
    return [
        a.arm(), a.disarm(), a.takeoff(10.0), a.land(), a.return_to_launch(), a.hold(),
        a.goto_location(11.0, 77.0, 30.0, 0.0), a.upload_mission([item]), a.start_mission(),
        a.pause_mission(), a.clear_mission(), a.set_return_to_launch_after_mission(True),
        a.upload_geofence([fence]), a.clear_geofence(),
    ]


async def test_every_command_is_refused_without_transmitting(adapter: Any) -> None:
    a, sent = adapter
    assert a.commands_enabled is False
    with warnings.catch_warnings():
        # An un-closed, never-awaited coroutine would warn here.
        warnings.simplefilter("error", RuntimeWarning)
        results = [await call for call in _calls(a)]
    assert sent == []
    for result in results:
        assert not result.success and not result.acknowledged
        assert result.result_code == "NOT_SUPPORTED_ON_MAVSDK_LINK"
