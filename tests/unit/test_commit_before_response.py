"""The request's transaction must commit before the response is sent.

With FastAPI's default dependency scope the code after ``yield`` runs once the
response has gone out. For the session dependency that meant a client could be
told "201 Created", immediately use the new id, and get "404 does not exist"
(found by the planning e2e test: a geofence created and then attached), or be
told an action succeeded whose commit then failed.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from fastapi import FastAPI

from app.api import deps
from app.api.deps import DbSession, get_session


def _run(app: FastAPI, order: list[str]) -> None:
    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        if message["type"] == "http.response.start":
            order.append("response")

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": "/thing", "raw_path": b"/thing", "query_string": b"",
        "root_path": "", "headers": [], "client": ("127.0.0.1", 1), "server": ("gcs", 80),
    }
    asyncio.run(app(scope, receive, send))


def test_session_dependency_commits_before_the_response() -> None:
    order: list[str] = []

    async def recording_session() -> AsyncIterator[object]:
        yield object()
        order.append("commit")

    app = FastAPI()
    app.dependency_overrides[get_session] = recording_session

    @app.post("/thing", status_code=201)
    async def create_thing(session: DbSession) -> dict:
        order.append("handler")
        return {}

    _run(app, order)
    assert order == ["handler", "commit", "response"]


def test_principal_lookup_shares_the_same_scope() -> None:
    # Both dependencies must resolve to one session with one commit point.
    assert deps.DbSessionDependency.scope == "function"
    assert DbSession.__metadata__[0] is deps.DbSessionDependency
