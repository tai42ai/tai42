"""A connection's record sealed for the store and opened from it."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError
from tai42_contract.connectors.errors import ConnectionSealMismatchError
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.store import StoredConnection
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.oauth import crypto
from tai42_skeleton.connectors.oauth.crypto import ConnectorBlobUnreadableError, ConnectorEncryptionConfigError
from tai42_skeleton.connectors.service.connection_service.letting_go import LettingGo, let_go
from tai42_skeleton.connectors.store import persistence
from tai42_skeleton.connectors.store.persistence import (
    ConnectionNotFoundError,
    load_record,
    load_record_with_blob,
    open_record,
    open_record_or_none,
    sealed_connection,
)

from ._connections_pg import FakePg, wire_store
from .conftest import CID, install, make_form_record, make_oauth_descriptor, make_oauth_record

TOKEN = "tok-never-to-be-logged"


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakePg:
    return wire_store(monkeypatch)[1]


def _sealing(record: ConnectionRecord, sealed: dict[str, Any]) -> StoredConnection:
    """``record`` stored with ``sealed`` in place of its secrets."""
    blob = crypto.encrypt(json.dumps(sealed).encode("utf-8"), aad=record.connection_id)
    return replace(sealed_connection(record), blob=blob)


def _not_parsing() -> StoredConnection:
    """A connection whose secrets decrypt but do not parse, a token among them."""
    sealed = json.loads(make_oauth_record().to_sealed_json())
    return _sealing(make_oauth_record(), {**sealed, "access_token": [TOKEN], "refresh_token": {"value": TOKEN}})


def _moved() -> StoredConnection:
    """A connection whose readable owner is not the one its secrets were sealed for."""
    record = make_oauth_record()
    record.access_token = SecretStr(TOKEN)
    connection = sealed_connection(record)
    return replace(connection, facts=connection.facts.model_copy(update={"owner": "user:mallory"}))


UNREADABLE = [
    (lambda: replace(_moved(), blob=b"\x01" + b"\x00" * 39), ConnectorBlobUnreadableError),
    (_not_parsing, ValidationError),
    (_moved, ConnectionSealMismatchError),
    (lambda: replace(_moved(), blob=b""), ConnectionSealMismatchError),
]
unreadable = pytest.mark.parametrize(
    ("make", "cause"), UNREADABLE, ids=["no key opens it", "does not parse", "sealed for another", "emptied"]
)


def _said(caplog: pytest.LogCaptureFixture, level: int) -> str:
    """The one record of ``level`` as a handler writes it, which carries no trace."""
    (record,) = [r for r in caplog.records if r.name == persistence.logger.name]
    assert (record.levelno, record.exc_info) == (level, None)
    return logging.Formatter().format(record)


# -- sealing -------------------------------------------------------------------


@pytest.mark.parametrize("make", [make_oauth_record, make_form_record, lambda: make_oauth_record(state="revoked")])
def test_a_sealed_record_opens_as_it_was(make: Any) -> None:
    record = make()
    connection = sealed_connection(record)
    assert connection.facts == record.facts()
    assert open_record(connection) == record


def test_the_stored_facts_hold_no_secret() -> None:
    record = make_oauth_record()
    record.access_token = SecretStr(TOKEN)
    connection = sealed_connection(record)
    assert TOKEN not in connection.facts.model_dump_json()
    assert TOKEN.encode() not in connection.blob


@pytest.mark.usefixtures("fresh_connectors")
def test_each_write_starts_the_session_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONNECTORS_MAX_SESSION_TTL", "3600")
    reset_all_settings()
    before = datetime.now(UTC)
    ends = sealed_connection(make_oauth_record()).session_expires_at
    assert ends is not None
    assert before + timedelta(hours=1) <= ends <= datetime.now(UTC) + timedelta(hours=1)


@pytest.mark.usefixtures("fresh_connectors")
def test_a_sealed_record_s_session_lives_as_long_as_its_connector_declares() -> None:
    install(make_oauth_descriptor().model_copy(update={"session_ttl": timedelta(hours=1)}))
    before = datetime.now(UTC)
    ends = sealed_connection(make_oauth_record()).session_expires_at
    assert ends is not None
    assert before + timedelta(hours=1) <= ends <= datetime.now(UTC) + timedelta(hours=1)


def test_an_ended_connection_opens_without_its_secrets() -> None:
    ended = replace(sealed_connection(make_oauth_record(state="revoked")), blob=b"")
    record = open_record(ended)
    assert (record.state, record.access_token, record.refresh_token) == ("revoked", None, None)


# -- the readings of one ---------------------------------------------------------


async def test_a_record_is_loaded_with_the_blob_it_was_opened_from(pg: FakePg) -> None:
    record = make_oauth_record()
    connection = sealed_connection(record)
    pg.keep(connection)
    assert await load_record_with_blob(CID) == (record, connection.blob)
    assert await load_record(CID) == record


@pytest.mark.parametrize("connection_id", [CID, "not-a-uuid"])
async def test_a_missing_and_a_malformed_id_are_the_same_answer(pg: FakePg, connection_id: str) -> None:
    with pytest.raises(ConnectionNotFoundError):
        await load_record(connection_id)
    with pytest.raises(ConnectionNotFoundError):
        await load_record_with_blob(connection_id, include_expired=True)


async def test_a_lapsed_record_is_loaded_where_the_reader_asks(pg: FakePg) -> None:
    record = make_oauth_record()
    pg.keep(replace(sealed_connection(record), session_expires_at=datetime.now(UTC) - timedelta(hours=1)))
    with pytest.raises(ConnectionNotFoundError):
        await load_record(CID)
    assert await load_record(CID, include_expired=True) == record


async def test_a_durable_reading_goes_past_the_cache(pg: FakePg) -> None:
    pg.keep(sealed_connection(make_oauth_record()))
    await load_record(CID)
    expired = make_oauth_record(state="expired")
    pg.keep(sealed_connection(expired))
    assert (await load_record(CID)).state == "connected"
    assert await load_record(CID, durable=True) == expired


@unreadable
async def test_an_unreadable_connection_raises_and_is_logged_by_its_id_and_cause(
    pg: FakePg, caplog: pytest.LogCaptureFixture, make: Any, cause: type[Exception]
) -> None:
    pg.keep(make())
    with pytest.raises(cause):
        await load_record(CID)
    said = _said(caplog, logging.ERROR)
    assert CID in said
    assert cause.__name__ in said
    assert TOKEN not in said


@unreadable
async def test_an_unreadable_connection_is_not_let_go_of_and_is_logged_by_its_id_and_cause(
    caplog: pytest.LogCaptureFixture, make: Any, cause: type[Exception]
) -> None:
    outcome = await let_go(make(), LettingGo(descriptor=None, revoke=None))
    assert outcome is not None
    assert outcome.outcome == "failed"
    (record,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    said = logging.Formatter().format(record)
    assert CID in said
    assert cause.__name__ in said
    assert TOKEN not in caplog.text


@unreadable
def test_an_unreadable_connection_among_many_is_none_and_logged_by_its_id_and_cause(
    caplog: pytest.LogCaptureFixture, make: Any, cause: type[Exception]
) -> None:
    assert open_record_or_none(make()) is None
    said = _said(caplog, logging.WARNING)
    assert CID in said
    assert cause.__name__ in said
    assert TOKEN not in said


async def test_a_missing_key_fails_every_reading(
    pg: FakePg, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    connection = sealed_connection(make_oauth_record())
    pg.keep(connection)
    monkeypatch.delenv("CONNECTORS_KEK", raising=False)
    reset_all_settings()
    with pytest.raises(ConnectorEncryptionConfigError):
        await load_record(CID)
    with pytest.raises(ConnectorEncryptionConfigError):
        open_record_or_none(connection)
    assert [r for r in caplog.records if r.name == persistence.logger.name] == []
