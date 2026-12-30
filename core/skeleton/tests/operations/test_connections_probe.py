"""The single-connection reachability probe: every credential from the record as served read-only."""

from __future__ import annotations

import pytest
from tai42_contract.connectors.providers import McpServerDescriptor, SubServiceDescriptor

from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.token_injection import ManagedAuth
from tai42_skeleton.operations import connections as conn_ops

from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_connections import hold_connections
from ..connectors.conftest import CID, install, make_form_record, make_form_stdio_descriptor


@pytest.fixture(autouse=True)
def _installed(monkeypatch):
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "x")
    # Access control off: the deployment's own principal reads every record.
    set_ownership_gate(monkeypatch, enable=False)
    install(make_form_stdio_descriptor())
    yield
    registry.reset_registry()


async def test_a_form_connection_is_probed_with_the_record_as_served_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    record = make_form_record(enabled_sub_services=["search"], config_values={"api_key": "k"})
    hold_connections(monkeypatch, record)
    served = make_form_record(enabled_sub_services=["search"], config_values={"api_key": "from-the-store"})
    calls: list[tuple] = []

    async def _serve(cid, *, allow_refresh=True, loaded=None):
        calls.append((cid, allow_refresh))
        return served

    probed: dict = {}

    async def _probe(descriptor, sub_service, *, auth):
        probed[sub_service] = auth
        return True

    monkeypatch.setattr(conn_ops, "serve_record", _serve)
    monkeypatch.setattr(conn_ops, "probe", _probe)
    view = await conn_ops.get_connection(connection_id=CID)
    assert view["unreachable_sub_services"] == []
    assert calls == [(CID, False)]
    assert probed == {"search": ManagedAuth(connection_id=CID, env={"api_key": "from-the-store"})}


async def test_a_connection_that_would_need_a_refresh_reads_unreachable_unprobed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = make_form_record(enabled_sub_services=["search"])
    hold_connections(monkeypatch, record)

    async def _serve(cid, *, allow_refresh=True, loaded=None):
        return None

    async def _probe(descriptor, sub_service, *, auth):
        raise AssertionError("nothing is probed without a credential in hand")

    monkeypatch.setattr(conn_ops, "serve_record", _serve)
    monkeypatch.setattr(conn_ops, "probe", _probe)
    view = await conn_ops.get_connection(connection_id=CID)
    assert view["unreachable_sub_services"] == ["search"]


async def test_a_connection_whose_connector_is_not_installed_has_nothing_reachable(monkeypatch) -> None:
    registry.reset_registry()
    record = make_form_record(enabled_sub_services=["search"])
    hold_connections(monkeypatch, record)
    view = await conn_ops.get_connection(connection_id=CID)
    assert view["unreachable_sub_services"] == ["search"]


async def test_a_sandbox_server_is_neither_probed_nor_told_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    registry.reset_registry()
    descriptor = make_form_stdio_descriptor()
    sandbox = SubServiceDescriptor(
        id="shell", display_name="Shell", mcp_server=McpServerDescriptor(type="sandbox", command="acme-mcp")
    )
    install(descriptor.model_copy(update={"sub_services": {**descriptor.sub_services, "shell": sandbox}}))
    record = make_form_record(enabled_sub_services=["search", "shell"])
    probed: list[str] = []

    async def _serve(cid, *, allow_refresh=True, loaded=None):
        return record

    async def _probe(descriptor, sub_service, *, auth):
        probed.append(sub_service)
        return False

    monkeypatch.setattr(conn_ops, "serve_record", _serve)
    monkeypatch.setattr(conn_ops, "probe", _probe)
    assert await conn_ops._probe_unreachable(record) == ["search"]
    assert probed == ["search"]
