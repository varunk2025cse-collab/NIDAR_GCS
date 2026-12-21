"""Regression tests for the sign-in and session hardening.

Each test pins one finding from the security review:

* failed sign-ins were audited inside the request transaction, which the 401
  rolled back, so no record of them survived;
* there was no throttle on failed sign-ins;
* ``X-Forwarded-For`` was trusted from any client, letting it forge the
  address in the audit log;
* WebSocket tokens travelled in the URL (and so into access logs);
* an open WebSocket never re-checked its account, so a deactivated operator
  kept receiving live aircraft data until the token expired.

No database and no aircraft: sessions are fakes, as in the rest of tests/unit.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.api.auth as auth_module
import app.api.websocket as ws_module
from app.api.deps import resolve_client_ip
from app.core.config import Settings
from app.core.enums import OperatorRole
from app.core.exceptions import AuthenticationError, RateLimitError
from app.core.security import SlidingWindowRateLimiter, create_access_token, hash_password
from app.realtime.websocket_manager import WebSocketManager
from app.schemas.auth import LoginRequest


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------
class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value


class RequestSession:
    """The request's session; its writes are discarded when the 401 is raised."""

    def __init__(self, operator: Any) -> None:
        self.operator = operator
        self.executed = 0

    async def execute(self, _stmt: Any) -> _Result:
        self.executed += 1
        return _Result(self.operator)


class IndependentSession:
    def __init__(self) -> None:
        self.statements: list[Any] = []
        self.committed = False

    async def execute(self, stmt: Any) -> None:
        self.statements.append(stmt)


class Recorder:
    def __init__(self) -> None:
        self.audits: list[dict[str, Any]] = []

    async def audit(self, **kwargs: Any) -> None:
        self.audits.append(kwargs)


def _services(settings: Settings) -> SimpleNamespace:
    return SimpleNamespace(
        settings=settings,
        events=Recorder(),
        login_account_limiter=SlidingWindowRateLimiter(
            limit=settings.login_failures_per_account, window_s=60
        ),
        login_source_limiter=SlidingWindowRateLimiter(
            limit=settings.login_failures_per_source, window_s=60
        ),
    )


def _operator(password: str = "correct horse battery", active: bool = True) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(), username="op1", full_name=None, role=OperatorRole.OPERATOR,
        is_active=active, last_login_at=None, failed_login_count=0,
        password_hash=hash_password(password),
    )


@pytest.fixture
def independent(monkeypatch: pytest.MonkeyPatch) -> list[IndependentSession]:
    opened: list[IndependentSession] = []

    @asynccontextmanager
    async def scope():  # type: ignore[no-untyped-def]
        session = IndependentSession()
        opened.append(session)
        yield session
        session.committed = True

    monkeypatch.setattr(auth_module, "session_scope_optional", scope)
    return opened


async def _login(services: Any, session: Any, password: str, ip: str = "10.0.0.5") -> Any:
    return await auth_module.login(
        LoginRequest(username="op1", password=password), session, services, "req-1", ip
    )


# ---------------------------------------------------------------------------
# failed sign-ins are recorded durably
# ---------------------------------------------------------------------------
async def test_failed_login_is_audited_in_its_own_committed_transaction(
    settings: Settings, independent: list[IndependentSession]
) -> None:
    services, request = _services(settings), RequestSession(_operator())
    with pytest.raises(AuthenticationError):
        await _login(services, request, "wrong password")

    [audit] = services.events.audits
    assert audit["result"] == "FAILED" and audit["source_ip"] == "10.0.0.5"
    # Not the request session, which the 401 rolls back.
    assert audit["session"] is independent[0] and audit["session"] is not request
    assert independent[0].committed
    # The failed-attempt counter is incremented in the same durable transaction.
    assert len(independent[0].statements) == 1


async def test_unknown_user_is_audited_without_touching_any_account(
    settings: Settings, independent: list[IndependentSession]
) -> None:
    services = _services(settings)
    with pytest.raises(AuthenticationError):
        await _login(services, RequestSession(None), "anything")
    assert services.events.audits[0]["result"] == "FAILED"
    assert independent[0].statements == [] and independent[0].committed


async def test_disabled_account_refusal_is_audited_durably(
    settings: Settings, independent: list[IndependentSession]
) -> None:
    services = _services(settings)
    with pytest.raises(AuthenticationError):
        await _login(services, RequestSession(_operator(active=False)), "correct horse battery")
    [audit] = services.events.audits
    assert audit["result"] == "REJECTED" and audit["session"] is independent[0]


async def test_refusal_still_raises_when_the_database_is_down(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def unreachable():  # type: ignore[no-untyped-def]
        yield None

    monkeypatch.setattr(auth_module, "session_scope_optional", unreachable)
    with pytest.raises(AuthenticationError):
        await _login(_services(settings), RequestSession(_operator()), "wrong")


# ---------------------------------------------------------------------------
# throttling
# ---------------------------------------------------------------------------
async def test_repeated_failures_are_throttled_before_the_password_is_checked(
    settings: Settings, independent: list[IndependentSession]
) -> None:
    services, request = _services(settings), RequestSession(_operator())
    for _ in range(settings.login_failures_per_account):
        with pytest.raises(AuthenticationError):
            await _login(services, request, "wrong")
    looked_up = request.executed

    with pytest.raises(RateLimitError):
        await _login(services, request, "correct horse battery")
    assert request.executed == looked_up  # refused before any database work


async def test_a_hostile_device_cannot_lock_the_operator_out(
    settings: Settings, independent: list[IndependentSession]
) -> None:
    services, request = _services(settings), RequestSession(_operator())
    for _ in range(settings.login_failures_per_account):
        with pytest.raises(AuthenticationError):
            await _login(services, request, "wrong", ip="10.0.0.66")
    # The operator's own station is unaffected.
    token = await _login(services, request, "correct horse battery", ip="10.0.0.5")
    assert token.access_token


async def test_success_clears_the_accounts_failure_count(
    settings: Settings, independent: list[IndependentSession]
) -> None:
    services, request = _services(settings), RequestSession(_operator())
    for _ in range(settings.login_failures_per_account - 1):
        with pytest.raises(AuthenticationError):
            await _login(services, request, "wrong")
    await _login(services, request, "correct horse battery")
    # A full allowance of fresh mistakes is available again.
    for _ in range(settings.login_failures_per_account - 1):
        with pytest.raises(AuthenticationError):
            await _login(services, request, "wrong")


def test_limiter_ensure_allowed_does_not_count() -> None:
    limiter = SlidingWindowRateLimiter(limit=1, window_s=60)
    for _ in range(5):
        limiter.ensure_allowed("k")
    limiter.record("k")
    with pytest.raises(RateLimitError):
        limiter.ensure_allowed("k")


# ---------------------------------------------------------------------------
# client address
# ---------------------------------------------------------------------------
def test_forwarded_for_is_ignored_from_an_untrusted_peer() -> None:
    assert resolve_client_ip("10.0.0.9", "1.2.3.4", set()) == "10.0.0.9"
    assert resolve_client_ip("10.0.0.9", "1.2.3.4", {"10.0.0.1"}) == "10.0.0.9"


def test_forwarded_for_is_walked_through_trusted_proxies_only() -> None:
    trusted = {"10.0.0.1", "10.0.0.2"}
    # The client prepended a forged entry; the proxies appended the truth.
    assert resolve_client_ip("10.0.0.1", "6.6.6.6, 192.168.1.20, 10.0.0.2", trusted) == (
        "192.168.1.20"
    )
    assert resolve_client_ip("10.0.0.1", "10.0.0.2", trusted) == "10.0.0.1"
    assert resolve_client_ip(None, "1.2.3.4", trusted) is None


# ---------------------------------------------------------------------------
# WebSocket authentication
# ---------------------------------------------------------------------------
class Accounts:
    """Stands in for the operators table, reachable or not."""

    def __init__(self) -> None:
        self.rows: dict[uuid.UUID, Any] = {}
        self.reachable = True

    def add(self, active: bool = True) -> uuid.UUID:
        oid = uuid.uuid4()
        self.rows[oid] = SimpleNamespace(is_active=active, role=OperatorRole.OPERATOR)
        return oid


@pytest.fixture
def accounts(monkeypatch: pytest.MonkeyPatch) -> Accounts:
    table = Accounts()

    class Session:
        async def get(self, _model: Any, oid: uuid.UUID) -> Any:
            return table.rows.get(oid)

    @asynccontextmanager
    async def scope():  # type: ignore[no-untyped-def]
        yield Session() if table.reachable else None

    monkeypatch.setattr(ws_module, "session_scope_optional", scope)
    return table


@pytest.fixture
def ws_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={"websocket_auth_timeout_s": 0.3, "websocket_session_recheck_s": 0.05}
    )


@pytest.fixture
def ws_app(ws_settings: Settings) -> FastAPI:
    app = FastAPI()
    app.include_router(ws_module.router)
    app.state.container = SimpleNamespace(
        settings=ws_settings,
        websockets=WebSocketManager(),
        fleet=SimpleNamespace(fleet_payload=lambda: {"drones": []}),
    )
    return app


def _token(settings: Settings, oid: uuid.UUID) -> str:
    return create_access_token(oid, "op1", OperatorRole.OPERATOR, settings)[0]


def _auth(token: str) -> dict[str, str]:
    return {"action": "authenticate", "token": token}


def test_first_frame_token_opens_the_socket(
    ws_app: FastAPI, ws_settings: Settings, accounts: Accounts
) -> None:
    token = _token(ws_settings, accounts.add())
    with TestClient(ws_app).websocket_connect("/ws/fleet") as ws:
        ws.send_json(_auth(token))
        assert ws.receive_json()["type"] == "CONNECTION_ESTABLISHED"
        assert ws.receive_json()["type"] == "FLEET_SNAPSHOT"


def test_a_token_in_the_url_is_not_accepted(
    ws_app: FastAPI, ws_settings: Settings, accounts: Accounts
) -> None:
    token = _token(ws_settings, accounts.add())
    with TestClient(ws_app).websocket_connect(f"/ws/fleet?token={token}") as ws:
        frame = ws.receive_json()  # nothing sent: times out
    assert frame["payload"]["code"] == "AUTHENTICATION_FAILED"


def test_nothing_is_sent_before_authentication(
    ws_app: FastAPI, ws_settings: Settings, accounts: Accounts
) -> None:
    with TestClient(ws_app).websocket_connect("/ws/fleet") as ws:
        ws.send_json({"action": "subscribe", "channels": ["fleet"]})
        frame = ws.receive_json()
    assert frame["type"] == "ERROR"
    assert frame["payload"]["code"] == "AUTHENTICATION_FAILED"


def test_a_deactivated_account_cannot_open_a_socket(
    ws_app: FastAPI, ws_settings: Settings, accounts: Accounts
) -> None:
    token = _token(ws_settings, accounts.add(active=False))
    with TestClient(ws_app).websocket_connect("/ws/fleet") as ws:
        ws.send_json(_auth(token))
        assert ws.receive_json()["payload"]["code"] == "AUTHENTICATION_FAILED"


def test_deactivation_ends_an_open_session(
    ws_app: FastAPI, ws_settings: Settings, accounts: Accounts
) -> None:
    oid = accounts.add()
    with TestClient(ws_app).websocket_connect("/ws/events") as ws:
        ws.send_json(_auth(_token(ws_settings, oid)))
        assert ws.receive_json()["type"] == "CONNECTION_ESTABLISHED"
        accounts.rows[oid].is_active = False
        frame = ws.receive_json()
    assert frame["type"] == "ERROR"
    assert frame["payload"]["code"] == "SESSION_ENDED"


def test_an_expired_token_is_refused(
    ws_app: FastAPI, ws_settings: Settings, accounts: Accounts
) -> None:
    expired = ws_settings.model_copy(update={"access_token_ttl_minutes": -1})
    with TestClient(ws_app).websocket_connect("/ws/fleet") as ws:
        ws.send_json(_auth(_token(expired, accounts.add())))
        assert ws.receive_json()["payload"]["code"] == "AUTHENTICATION_FAILED"


def test_database_outage_keeps_the_read_only_view_and_rechecks_later(
    ws_app: FastAPI, ws_settings: Settings, accounts: Accounts
) -> None:
    oid = accounts.add()
    accounts.reachable = False
    with TestClient(ws_app).websocket_connect("/ws/events") as ws:
        ws.send_json(_auth(_token(ws_settings, oid)))
        assert ws.receive_json()["type"] == "CONNECTION_ESTABLISHED"
        # Deactivated during the outage: enforced once the database is back.
        accounts.rows[oid].is_active = False
        accounts.reachable = True
        assert ws.receive_json()["payload"]["code"] == "SESSION_ENDED"


async def test_session_watch_ends_the_session_at_token_expiry(ws_settings: Settings) -> None:
    ended: list[str] = []
    client = SimpleNamespace(
        principal=SimpleNamespace(expires_at=datetime.now(UTC) + timedelta(seconds=0.05)),
    )

    async def end(_container: Any, _client: Any, message: str) -> None:
        ended.append(message)

    original = ws_module._end_session
    ws_module._end_session = end  # type: ignore[assignment]
    try:
        container = SimpleNamespace(settings=ws_settings.model_copy(
            update={"websocket_session_recheck_s": 60}))
        await asyncio.wait_for(ws_module._watch_session(container, client), timeout=2)
    finally:
        ws_module._end_session = original  # type: ignore[assignment]
    assert ended == ["Access token expired"]
