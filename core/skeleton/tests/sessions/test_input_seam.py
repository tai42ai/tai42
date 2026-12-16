"""The input seam's refusals before any write: no door context, a door the registry does not hold, an empty input."""

from __future__ import annotations

import pytest
from tai42_contract.doors import MissingDoorContextError
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateContext

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions import input_seam
from tai42_skeleton.operations.sessions.input_seam import InputDoorNotHeldError, deliver_input
from tai42_skeleton.states.context import state_context

from .conftest import SESSIONS_DOOR

_ID = "0b9e4c7e-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _no_session_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never(session_id: str, *, delivering: bool = False) -> None:
        raise AssertionError("the seam read the session before its door refusal")

    monkeypatch.setattr(input_seam, "reached_session", _never)


async def test_an_input_under_no_door_context_is_an_internal_error_of_the_bypass_class() -> None:
    with pytest.raises(MissingDoorContextError):
        await deliver_input(_ID, SessionInput(text="hi"))


async def test_an_input_through_a_door_the_registry_does_not_hold_is_refused_in_the_route_form() -> None:
    with (
        state_context(StateContext(door="api:nowhere", candidates=None, thread=None)),
        pytest.raises(InputDoorNotHeldError) as raised,
    ):
        await deliver_input(_ID, SessionInput(text="hi"))
    assert raised.value.status == 500
    assert str(raised.value) == "input through door api:nowhere, which the registry does not hold"


async def test_an_empty_input_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(input_seam, "lookup_door", lambda name: None)
    with (
        state_context(SESSIONS_DOOR),
        pytest.raises(BadRequestError, match=r"^empty input$"),
    ):
        await deliver_input(_ID, SessionInput())


@pytest.fixture
def media_world(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[tuple[str, str]]]:
    """An input seam whose attachments ``m1`` and ``m2`` are alice's pending media; ``m2`` refuses its bind."""
    from types import SimpleNamespace

    from tai42_contract.interactions import MediaNotFoundError

    from tai42_skeleton.operations.sessions import media_binding
    from tai42_skeleton.sessions import inputs

    calls: dict[str, list[tuple[str, str]]] = {"bound": [], "unbound": [], "released": []}
    metas = {
        media_id: SimpleNamespace(media_id=media_id, pending=True, owner_principal="alice", kind=None)
        for media_id in ("m1", "m2", "m3")
    }

    async def reached(session_id: str, *, delivering: bool = False) -> object:
        return SimpleNamespace(id=session_id, kind="scripted")

    async def get(media_id: str) -> object:
        return metas[media_id]

    async def bind(media_id: str, *, principal: str, input_id: str) -> object:
        if media_id == "m2":
            raise MediaNotFoundError(media_id)
        calls["bound"].append((media_id, input_id))
        return metas[media_id]

    async def unbind(media_id: str, *, input_id: str) -> None:
        calls["unbound"].append((media_id, input_id))

    async def release(media_id: str, *, input_id: str) -> None:
        calls["released"].append((media_id, input_id))

    monkeypatch.setattr(input_seam, "lookup_door", lambda name: None)
    monkeypatch.setattr(input_seam, "reached_session", reached)
    monkeypatch.setattr(input_seam, "ended_detail", lambda record, now: None)
    monkeypatch.setattr(media_binding, "caller", lambda: "alice")
    monkeypatch.setattr(media_binding, "kind_reads_images", lambda name: False)
    monkeypatch.setattr(
        media_binding, "get_conversations_manager", lambda: SimpleNamespace(media_meta=SimpleNamespace(get=get))
    )
    monkeypatch.setattr(media_binding, "bind_media_to_input", bind)
    monkeypatch.setattr(inputs, "unbind_media_from_input", unbind)
    monkeypatch.setattr(inputs, "release_media_of_input", release)
    return calls


async def test_an_input_whose_later_attachment_fails_to_bind_unbinds_the_earlier_one(
    media_world: dict[str, list[tuple[str, str]]],
) -> None:
    with (
        state_context(SESSIONS_DOOR),
        pytest.raises(BadRequestError, match=r"^media m2 is unknown, expired or not yours$"),
    ):
        await deliver_input(_ID, SessionInput(text="hi", attachments=["m1", "m2"]))
    (input_id,) = {input_id for _, input_id in media_world["bound"]}
    assert media_world["bound"] == [("m1", input_id)]
    assert media_world["unbound"] == [("m1", input_id), ("m2", input_id)]
    assert media_world["released"] == []


async def test_an_input_whose_write_fails_after_every_bind_unbinds_every_one(
    media_world: dict[str, list[tuple[str, str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def write_fails(*args: object) -> object:
        raise ConnectionError("the database is gone")

    monkeypatch.setattr(input_seam, "_write_input", write_fails)
    with (
        state_context(SESSIONS_DOOR),
        pytest.raises(ConnectionError, match=r"^the database is gone$"),
    ):
        await deliver_input(_ID, SessionInput(text="hi", attachments=["m1", "m3"]))
    (input_id,) = {input_id for _, input_id in media_world["bound"]}
    assert media_world["bound"] == [("m1", input_id), ("m3", input_id)]
    assert media_world["unbound"] == media_world["bound"]
    assert media_world["released"] == []
