"""A vendor's refusal of a connection's credential, written on the connection and told to its owner."""

from __future__ import annotations

import importlib

import pytest
from tai42_contract.connectors.service import ConnectionConflictError

from tai42_skeleton.access_control.write_audience import Addressee
from tai42_skeleton.connectors.service.connection_service import ConnectionNotFoundError, write_error

from ..conftest import CID, OWNER, make_oauth_record

TEXT = "the token was refused"


@pytest.fixture
def told(monkeypatch) -> list[tuple[str, str]]:
    """Each notification as its message and the principal it is addressed to."""
    # The package exports the function under its module's name.
    module = importlib.import_module("tai42_skeleton.connectors.service.connection_service.write_error")
    sent: list[tuple[str, str]] = []

    async def addressee_of(principal: str) -> Addressee:
        return Addressee(principal=principal, kind="human")

    async def record_notification(message: str, *, address: Addressee) -> dict:
        sent.append((message, address.principal))
        return {}

    monkeypatch.setattr(module, "addressee_of", addressee_of)
    monkeypatch.setattr(module, "record_notification", record_notification)
    return sent


@pytest.mark.parametrize("visibility", ["private", "shared"])
async def test_the_connection_is_written_in_error_with_its_secrets_kept_and_its_owner_told(harness, told, visibility):
    _, records, _, _, _, _ = harness
    held = make_oauth_record(visibility=visibility)
    records[CID] = held
    await write_error(CID, TEXT)
    assert records[CID] == held.rewritten({"state": "error", "state_text": TEXT})
    assert told == [(f"Acme · user@acme.test: {TEXT}", OWNER)]


async def test_each_write_tells_the_owner_once(harness, told):
    _, records, _, _, _, _ = harness
    records[CID] = make_oauth_record()
    await write_error(CID, TEXT)
    await write_error(CID, "refused again")
    assert records[CID].state_text == "refused again"
    assert [message for message, _ in told] == [
        f"Acme · user@acme.test: {TEXT}",
        "Acme · user@acme.test: refused again",
    ]


async def test_a_revoked_connection_takes_no_error_and_nobody_is_told(harness, told):
    _, records, _, _, _, _ = harness
    held = make_oauth_record(state="revoked")
    records[CID] = held
    with pytest.raises(ConnectionConflictError, match=f"^connection {CID} is revoked$"):
        await write_error(CID, TEXT)
    assert records[CID] == held
    assert told == []


async def test_a_connection_that_is_gone_is_not_found(harness, told):
    with pytest.raises(ConnectionNotFoundError):
        await write_error(CID, TEXT)
    assert told == []
