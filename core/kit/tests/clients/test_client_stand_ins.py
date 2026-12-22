"""The client stand-ins: a ``client_ctx`` that yields one client or the client set per class, the
three ``clients`` facets, and a queued reply."""

from __future__ import annotations

import pytest

from tai42_kit.clients.testing import (
    ClientsByClass,
    ClientsYieldingOne,
    PooledClients,
    client_ctx_by_class,
    client_ctx_yielding,
    queued_response,
)


class _First:
    pass


class _Second:
    pass


async def test_client_ctx_yielding_yields_its_client_for_any_class() -> None:
    client = object()
    ctx = client_ctx_yielding(client)
    async with ctx(_First, None, fresh=True) as first, ctx(_Second) as second:
        assert first is client
        assert second is client


async def test_client_ctx_by_class_yields_the_class_client_and_records_each_opening() -> None:
    first, opened = object(), []
    ctx = client_ctx_by_class({_First: first}, opened)
    async with ctx(_First) as client:
        assert client is first
    with pytest.raises(AssertionError, match="unexpected client class"):
        async with ctx(_Second):
            pass
    assert opened == [_First, _Second]


async def test_clients_by_class_records_each_opening_and_refuses_an_unset_class() -> None:
    clients = ClientsByClass()
    clients.by_class[_First] = first = object()
    async with clients.client_ctx(_First, "settings", fresh=True) as client:
        assert client is first
    assert clients.openings == [{"client_cls": _First, "settings": "settings", "fresh": True}]
    with pytest.raises(RuntimeError, match="test must set a stub client for _Second"):
        clients.client_ctx(_Second)


async def test_clients_yielding_one_answers_every_class_once_set() -> None:
    clients = ClientsYieldingOne()
    with pytest.raises(RuntimeError, match="before opening _First"):
        clients.client_ctx(_First)
    clients.client = client = object()
    async with clients.client_ctx(_Second) as opened:
        assert opened is client


def test_pooled_clients_opens_through_the_kit_facade(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[object, object, bool, dict[str, object]]] = []

    def recording_client_ctx(client_cls: object, settings: object, *, fresh: bool, **kwargs: object) -> str:
        seen.append((client_cls, settings, fresh, kwargs))
        return "opened"

    monkeypatch.setattr("tai42_kit.clients.testing.client_ctx", recording_client_ctx)
    assert PooledClients().client_ctx(_First, "settings", label="x") == "opened"
    assert seen == [(_First, "settings", False, {"label": "x"})]


def test_queued_response_carries_its_body_headers_and_a_request() -> None:
    reply = queued_response(201, json={"id": 1}, headers={"X-Id": "1"})
    assert reply.status_code == 201
    assert reply.json() == {"id": 1}
    assert reply.headers["X-Id"] == "1"
    assert reply.request.url == "https://queued.example/"
    assert queued_response(502, text="down").text == "down"
