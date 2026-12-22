"""The close door's refusal: the close's own text, typed by the ``close_refused`` code a client offers ``force`` on."""

from __future__ import annotations

import pytest
from tai42_contract.sessions import SessionRecord

from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.sessions import session_acts


def _reached(monkeypatch: pytest.MonkeyPatch, record: SessionRecord) -> list[bool]:
    """``record`` is the session the door reaches; the forces of its closes are recorded."""
    closes: list[bool] = []

    async def reached_session(session_id: str) -> SessionRecord:
        assert session_id == record.id
        return record

    async def close_reached(closed: SessionRecord, force: bool) -> dict[str, object]:
        closes.append(force)
        return {}

    monkeypatch.setattr(session_acts, "reached_session", reached_session)
    monkeypatch.setattr(session_acts, "close_reached", close_reached)
    return closes


@pytest.mark.parametrize(
    ("record", "refusal"),
    [
        (
            SessionRecord.model_construct(id="s-1", state="running", open_work={}),
            "a turn is running; close with force to stop it",
        ),
        (
            SessionRecord.model_construct(id="s-1", state="idle", open_work={"w-1": 1}),
            "the session has 1 open work items; close with force to end them",
        ),
    ],
)
async def test_a_close_without_force_is_refused_with_the_close_refused_code(
    monkeypatch: pytest.MonkeyPatch, record: SessionRecord, refusal: str
) -> None:
    closes = _reached(monkeypatch, record)

    with pytest.raises(ConflictError) as refused:
        await session_acts.close_session("s-1")

    assert (refused.value.message, refused.value.extra) == (refusal, {"code": "close_refused"})
    assert closes == []


async def test_a_close_with_force_is_not_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    closes = _reached(monkeypatch, SessionRecord.model_construct(id="s-1", state="running", open_work={}))

    await session_acts.close_session("s-1", force=True)

    assert closes == [True]


def test_the_http_door_answers_the_close_refusal_with_its_code(monkeypatch: pytest.MonkeyPatch) -> None:
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance

    with tai42_app.bound(instance.build_app()):
        from tai42_skeleton.routers import sessions as router

    closes = _reached(monkeypatch, SessionRecord.model_construct(id="s-1", state="running", open_work={}))
    routes = [Route("/api/sessions/{session_id}/close", router.close_session, methods=["POST"])]
    response = TestClient(Starlette(routes=routes)).post("/api/sessions/s-1/close", json={})

    assert response.status_code == 409
    assert response.json() == {"error": "a turn is running; close with force to stop it", "code": "close_refused"}
    assert closes == []
