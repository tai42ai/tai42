"""Channels router: the authed catalog door lists the registered channels, each with its
connector or its identity hint, inside the ``{"data": ...}`` envelope."""

from __future__ import annotations

import pytest
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.channels import SendOutcome

from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.routers import channels as router

from .._fakes.addressing_channels import DeliverOnlyChannel
from .._http_requests import http_request
from .._http_responses import response_json


class _Chan(DeliverOnlyChannel):
    async def deliver(self, delivery) -> SendOutcome:
        return self.outcome(delivery, [])


@pytest.fixture
def registry(process_app_bound: TaiMCP):
    """The process app's channel registry, with ``tai42_app`` bound to that same
    app so the route resolves channels from it; cleared after the test."""
    reg = process_app_bound._channel_registry
    reg.reset()
    try:
        yield reg
    finally:
        reg.reset()


def _get_request() -> Request:
    return http_request("GET", "/api/channels")


async def test_list_channels_empty(registry) -> None:
    resp = await router.list_channels(_get_request())
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"channels": []}}


class _HintedChan(_Chan):
    identity_hint = "The number clients text."


class _ConnectedChan(_HintedChan):
    connector_id = "acme"


async def test_list_channels_returns_sorted_entries_with_their_connector_or_their_hint(registry) -> None:
    tai42_app.channels.register("c", _ConnectedChan())
    tai42_app.channels.register("b", _Chan())
    tai42_app.channels.register("a", _HintedChan())
    resp = await router.list_channels(_get_request())
    assert response_json(resp) == {
        "data": {
            "channels": [
                {"name": "a", "connector_id": None, "identity_hint": "The number clients text."},
                {"name": "b", "connector_id": None, "identity_hint": None},
                {"name": "c", "connector_id": "acme", "identity_hint": None},
            ]
        }
    }
