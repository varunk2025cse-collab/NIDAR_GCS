"""Offline regressions for the SITL MAVLink gate and source identity."""

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import (
    ConnectionConfig,
    DroneConfig,
    DroneRole,
    FleetConfig,
    TelemetryRatesConfig,
)
from app.drone.connection import DroneConnection
from app.drone.pymavlink_adapter import PymavlinkArduPilotAdapter
from app.realtime.event_bus import EventBus


def _adapter() -> PymavlinkArduPilotAdapter:
    drone = DroneConfig(
        drone_id="D1", role=DroneRole.SCOUT, system_id=1, component_id=1,
        autopilot="ARDUPILOT", link="pymavlink", commands="sitl",
        connection_endpoint="tcpout://127.0.0.1:5760",
    )
    return PymavlinkArduPilotAdapter(drone, ConnectionConfig())


@pytest.mark.parametrize("value", [
    None, float("nan"), float("inf"), -float("inf"), 0.0, -1.0, True, "1.0",
])
def test_invalid_sim_speedup_never_enables_commands_or_followup_sends(
    value: float | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        adapter = _adapter()
        adapter._conn = SimpleNamespace(mav=None, close=lambda: None)

        async def params(*_args: Any, **_kwargs: Any) -> dict[str, float | None]:
            return {"SIM_SPEEDUP": value}

        monkeypatch.setattr(adapter, "read_parameters", params)
        with pytest.raises(PermissionError, match="SITL verification failed"):
            await adapter._enable_command_link_if_simulator()
        assert adapter.commands_enabled is False
        assert adapter.simulator_verified is False
        assert adapter._sent == {}
        with pytest.raises(PermissionError, match="successful simulator verification"):
            adapter._send_allowed(176, 33, 1)
        assert adapter._sent == {}
        assert adapter._heartbeat_task is None

    asyncio.run(scenario())


def test_positive_finite_sim_speedup_enables_only_after_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        adapter = _adapter()
        adapter._conn = SimpleNamespace(mav=None, close=lambda: None)

        async def params(*_args: Any, **_kwargs: Any) -> dict[str, float | None]:
            assert adapter._simulator_probe_in_progress
            return {"SIM_SPEEDUP": 1.0}

        monkeypatch.setattr(adapter, "read_parameters", params)
        await adapter._enable_command_link_if_simulator()
        assert adapter.simulator_verified is True
        assert adapter.commands_enabled is True
        await adapter.disconnect()
        assert adapter.simulator_verified is False
        assert adapter.commands_enabled is False

    asyncio.run(scenario())


def test_sim_speedup_parameter_request_is_the_only_preverification_read() -> None:
    adapter = _adapter()
    adapter._conn = SimpleNamespace(mav=SimpleNamespace(param_request_read_send=lambda *_: None))
    with pytest.raises(PermissionError, match="simulator gate"):
        adapter._send_param_read("ARMING_CHECK")
    adapter._simulator_probe_in_progress = True
    adapter._send_param_read("SIM_SPEEDUP")
    with pytest.raises(PermissionError, match="simulator gate"):
        adapter._send_param_read("SIM_SPEEDUP\x00")
    assert adapter._sent["PARAM_REQUEST_READ"] == 1


@pytest.mark.parametrize("source_system,source_component", [(1, 42), (2, 1)])
def test_unexpected_source_cannot_satisfy_parameter_or_ack_waiter(
    source_system: int, source_component: int,
) -> None:
    async def scenario() -> None:
        adapter = _adapter()
        loop = asyncio.get_running_loop()
        param_waiter: asyncio.Future[float] = loop.create_future()
        adapter._param_waiters["SIM_SPEEDUP"] = param_waiter
        ack_queue: asyncio.Queue[Any] = asyncio.Queue()
        adapter._ack_queues[400] = ack_queue

        class Message:
            def __init__(self, kind: str) -> None:
                self.kind = kind

            def get_srcSystem(self) -> int:
                return source_system

            def get_srcComponent(self) -> int:
                return source_component

            def get_type(self) -> str:
                return self.kind

        adapter._handle(Message("PARAM_VALUE"))
        adapter._handle(Message("COMMAND_ACK"))
        assert not param_waiter.done()
        assert ack_queue.empty()
        assert adapter._params_seen == []

    asyncio.run(scenario())


def test_wrong_parameter_name_cannot_satisfy_sim_speedup_waiter() -> None:
    async def scenario() -> None:
        adapter = _adapter()
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[float] = loop.create_future()
        adapter._param_waiters["SIM_SPEEDUP"] = waiter

        class Parameter:
            param_id = b"SIM_SPEEDU"
            param_value = 1.0

            def get_srcSystem(self) -> int:
                return 1

            def get_srcComponent(self) -> int:
                return 1

            def get_type(self) -> str:
                return "PARAM_VALUE"

        adapter._handle(Parameter())
        assert not waiter.done()
        assert adapter._params_seen == [("SIM_SPEEDU", 1.0)]

    asyncio.run(scenario())


def test_wrong_system_or_component_cannot_update_telemetry() -> None:
    adapter = _adapter()

    class Heartbeat:
        autopilot = 3
        type = 2
        base_mode = 0
        custom_mode = 0

        def __init__(self, system: int, component: int) -> None:
            self.system, self.component = system, component

        def get_srcSystem(self) -> int:
            return self.system

        def get_srcComponent(self) -> int:
            return self.component

        def get_type(self) -> str:
            return "HEARTBEAT"

    adapter._handle(Heartbeat(1, 42))
    adapter._handle(Heartbeat(2, 1))
    assert adapter._topics["_heartbeat"].last is None
    assert adapter._last_heartbeat is None


def test_nan_is_not_finite() -> None:
    assert not math.isfinite(float("nan"))


def test_unverified_sitl_connection_never_schedules_config_parameter_reads() -> None:
    async def scenario() -> None:
        drone = _adapter()._config
        fleet = FleetConfig(drones=[
            DroneConfig(
                drone_id=f"D{system_id}",
                role=DroneRole.DELIVERY if system_id == 3 else DroneRole.SCOUT,
                system_id=system_id,
                component_id=1,
                autopilot="ARDUPILOT",
                link="pymavlink",
                commands="sitl",
                connection_endpoint=f"tcpout://127.0.0.1:{5760 + 10 * (system_id - 1)}",
            )
            for system_id in (1, 2, 3)
        ])
        connection = DroneConnection(
            drone,
            ConnectionConfig(),
            TelemetryRatesConfig(),
            EventBus(),
            fleet_config=fleet,
        )
        calls = 0

        async def read_parameters(_names: list[str]) -> dict[str, float | None]:
            nonlocal calls
            calls += 1
            return {}

        connection._adapter = SimpleNamespace(
            simulator_verified=False,
            read_parameters=read_parameters,
        )
        assert await connection.read_autopilot_config() is None
        assert calls == 0

    asyncio.run(scenario())


def test_direct_sitl_connection_cannot_assert_its_own_fleet_validation() -> None:
    with pytest.raises(ValueError, match="complete validated fleet config"):
        DroneConnection(
            _adapter()._config,
            ConnectionConfig(),
            TelemetryRatesConfig(),
            EventBus(),
        )


def test_adapter_closes_transport_when_post_open_process_recheck_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        adapter = _adapter()
        calls = 0

        class Transport:
            port = SimpleNamespace()
            closed = False

            def close(self) -> None:
                self.closed = True

        transport = Transport()

        def process_check(*_args: Any) -> object:
            nonlocal calls
            calls += 1
            if calls == 1:
                return object()
            raise PermissionError("process identity changed")

        monkeypatch.setattr("app.drone.sitl_guard.validate_sitl_process", process_check)
        monkeypatch.setattr(
            "app.drone.pymavlink_adapter.mavutil.mavlink_connection",
            lambda *_args, **_kwargs: transport,
        )
        with pytest.raises(PermissionError, match="process identity changed"):
            await adapter.connect(0.1)
        assert transport.closed is True
        assert adapter._conn is None

    asyncio.run(scenario())
