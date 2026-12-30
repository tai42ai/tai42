"""A session's way hosts at its create: the way of the one sign-in credential the resolver's order reaches, expanded
over its non-secret values — the owner's or the shared connection as chosen, else the fall-back setting's value —,
none where the order reaches no credential, and the create's spec carrying them beside the engine hosts."""

from __future__ import annotations

import base64
import json
import socket
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from ipaddress import ip_network
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import SecretStr
from tai42_contract.connectors import ConnectionRefusedByResolverError, ConnectorDescriptor, InstalledConnector
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.store import StoredConnection
from tai42_contract.sandbox import SandboxPolicy, SandboxSessionSpec
from tai42_contract.sessions import AgentTemplate
from tai42_kit.net.name_lookup_testing import lookup_answering
from tai42_kit.sandbox import ClaimRenewal, ProviderRef, ReadyEnvironment
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.network import ReachEntry, ReachPolicy
from tai42_kit.sandbox.reach_in_force import put_reach_in_force
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.oauth import crypto
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime import resolver
from tai42_skeleton.connectors.store.persistence import sealed_connection
from tai42_skeleton.sessions import way_hosts
from tai42_skeleton.sessions.actor import compute
from tai42_skeleton.sessions.actor.compute import StepFailedError, bring_compute_up
from tai42_skeleton.sessions.actor.held import HeldSession, Hold
from tai42_skeleton.sessions.way_hosts import WayHostsUnreadError, session_way_hosts

from ._scripted_kind import ScriptedKind
from .conftest import PreparingSandbox

_CONNECTOR = "neutral_signin"
_FALLBACK = "NEUTRAL_SIGNIN_FALLBACK"
_OWNER = "user:alice"
_FIELD_DEFS: list[dict[str, Any]] = [
    {"key": "region", "label": "Region", "target": "env", "required": False},
    {"key": "base_url", "label": "Base URL", "target": "env", "required": False},
    {"key": "token", "label": "Token", "target": "env", "secret": True},
]


def _descriptor() -> ConnectorDescriptor:
    return ConnectorDescriptor.model_validate(
        {
            "id": _CONNECTOR,
            "ways": [
                {
                    "id": "regional",
                    "label": "Regional key",
                    "credential": {"kind": "form", "fields": _FIELD_DEFS},
                    "hosts": [
                        "api.{region}.example.test",
                        "{base_url}",
                        {"field": "region", "hosts": {"eu": "eu-auth.example.test"}, "otherwise": "auth.example.test"},
                    ],
                },
                {
                    "id": "plain",
                    "label": "Plain key",
                    "credential": {"kind": "form", "fields": [{"key": "token", "label": "T", "target": "env"}]},
                },
            ],
        }
    )


@pytest.fixture(autouse=True)
def installed_signin() -> Iterator[None]:
    registry.reset_registry()
    registry.register_connector(
        InstalledConnector(item="neutral-kind", plugin="neutral-kind", display_name="Neutral", connector=_descriptor())
    )
    yield
    registry.reset_registry()


def _kind(*, connector: str | None = _CONNECTOR, fallback: str | None = _FALLBACK) -> ScriptedKind:
    kind = ScriptedKind("neutral-kind")
    kind.signin_connector = connector
    kind.signin_fallback_setting = fallback
    return kind


def _record(way: str, values: dict[str, str], *, shared: bool = False, state: str = "connected") -> ConnectionRecord:
    now = datetime.now(UTC)
    return ConnectionRecord.model_validate(
        {
            "owner": _OWNER if not shared else "user:bob",
            "visibility": "shared" if shared else "private",
            "shared_with": "*" if shared else None,
            "connection_id": "11111111-1111-4111-8111-111111111111",
            "connector_id": _CONNECTOR,
            "connector_display_name": "Neutral",
            "way": way,
            "kind": "form",
            "config_values": {key: SecretStr(value) for key, value in values.items()},
            "state": state,
            "state_text": "the grant ended" if state == "error" else None,
            "single": True,
            "created_at": now,
            "credential_written_at": now,
        }
    )


def _choosing(monkeypatch: pytest.MonkeyPatch, record: ConnectionRecord | None) -> list[tuple[str, str]]:
    asked: list[tuple[str, str]] = []

    async def chosen(connector_id: str, principal: str) -> ConnectionRecord | None:
        asked.append((connector_id, principal))
        return record

    monkeypatch.setattr(way_hosts, "chosen_signin_record", chosen)
    return asked


@pytest.mark.parametrize("shared", [False, True])
async def test_the_chosen_connection_s_way_expands_over_its_non_secret_values(
    monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    record = _record(
        "regional", {"region": "eu", "base_url": "https://gw.example.test/v1", "token": "s"}, shared=shared
    )
    asked = _choosing(monkeypatch, record)
    names = await session_way_hosts(_kind(), _OWNER)
    assert names == ["api.eu.example.test", "gw.example.test", "eu-auth.example.test"]
    assert asked == [(_CONNECTOR, _OWNER)]


@pytest.mark.parametrize("state", ["error", "expired"])
async def test_a_connection_in_a_refusing_state_gives_its_way_s_hosts_as_a_connected_one(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    _choosing(monkeypatch, _record("regional", {"region": "us", "token": "s"}, state=state))
    assert await session_way_hosts(_kind(), _OWNER) == ["api.us.example.test", "auth.example.test"]


async def test_a_revoked_connection_holding_no_value_gives_no_host_its_way_reads_a_value_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _choosing(monkeypatch, _record("regional", {}, state="revoked"))
    assert await session_way_hosts(_kind(), _OWNER) == []


async def test_a_secret_field_s_value_is_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    record = _record("regional", {"region": "eu", "token": "s"})
    read: list[str] = []

    class _Watched(SecretStr):
        def get_secret_value(self) -> str:
            read.append("token")
            return super().get_secret_value()

    record.config_values["token"] = _Watched("s")
    _choosing(monkeypatch, record)
    await session_way_hosts(_kind(), _OWNER)
    assert read == []


async def test_a_way_declaring_no_hosts_gives_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _choosing(monkeypatch, _record("plain", {"token": "s"}))
    assert await session_way_hosts(_kind(), _OWNER) == []


async def test_with_no_connection_the_fall_back_setting_s_value_s_way_expands(monkeypatch: pytest.MonkeyPatch) -> None:
    _choosing(monkeypatch, None)
    monkeypatch.setenv(_FALLBACK, json.dumps({"way": "regional", "fields": {"region": "ap", "token": "s"}}))
    assert await session_way_hosts(_kind(), _OWNER) == ["api.ap.example.test", "auth.example.test"]


async def test_none_where_the_order_reaches_no_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    _choosing(monkeypatch, None)
    monkeypatch.delenv(_FALLBACK, raising=False)
    assert await session_way_hosts(_kind(), _OWNER) == []
    assert await session_way_hosts(_kind(fallback=None), _OWNER) == []


async def test_a_kind_with_no_sign_in_connector_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _choosing(monkeypatch, None)
    assert await session_way_hosts(_kind(connector=None, fallback=None), _OWNER) == []
    assert asked == []


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("not json", f"{_FALLBACK} must be an object {{way, fields}}"),
        (json.dumps({"way": "regional"}), f"{_FALLBACK} must be an object {{way, fields}}"),
        (json.dumps({"way": "nope", "fields": {}}), f"{_FALLBACK}: no way nope; the ways are regional, plain"),
        (json.dumps({"way": "regional", "fields": {"region": "eu"}}), f"{_FALLBACK}: way regional requires token"),
        (
            json.dumps({"way": "regional", "fields": {"token": "s", "zone": "a"}}),
            f"{_FALLBACK}: zone is not a field of way regional",
        ),
    ],
)
async def test_a_fall_back_value_no_connect_could_make_is_unread_with_its_text(
    monkeypatch: pytest.MonkeyPatch, value: str, text: str
) -> None:
    _choosing(monkeypatch, None)
    monkeypatch.setenv(_FALLBACK, value)
    with pytest.raises(WayHostsUnreadError) as unread:
        await session_way_hosts(_kind(), _OWNER)
    assert str(unread.value) == text


async def test_a_chooser_refusal_is_unread_with_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(connector_id: str, principal: str) -> ConnectionRecord | None:
        raise ConnectionRefusedByResolverError("you hold 2 accounts for Neutral: name one in connection")

    monkeypatch.setattr(way_hosts, "chosen_signin_record", refused)
    with pytest.raises(WayHostsUnreadError, match="you hold 2 accounts for Neutral"):
        await session_way_hosts(_kind(), _OWNER)


async def test_a_record_whose_way_the_connector_no_longer_declares_is_unread_with_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _choosing(monkeypatch, _record("retired", {"token": "s"}))
    with pytest.raises(WayHostsUnreadError) as unread:
        await session_way_hosts(_kind(), _OWNER)
    assert str(unread.value) == (
        f"connection 11111111-1111-4111-8111-111111111111: way retired is not a way of connector {_CONNECTOR}"
    )


async def test_a_sign_in_connector_out_of_the_owner_s_reach_is_unread_with_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _choosing(monkeypatch, None)
    registry.reset_registry()
    with pytest.raises(WayHostsUnreadError) as unread:
        await session_way_hosts(_kind(), _OWNER)
    assert str(unread.value) == f"connector {_CONNECTOR} is not yours or does not exist"


class _RecordingSandbox(PreparingSandbox):
    """The suite's provider, each create's spec kept."""

    def __init__(self) -> None:
        super().__init__()
        self.specs: list[SandboxSessionSpec] = []

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        self.specs.append(spec)
        return await super()._create_compute(row, spec, way_host_addresses, environment, renew)


# The way hosts a held session's create resolves, each to one public address; no other name resolves.
_EXAMPLE_ADDRESSES = {name: ["93.184.216.34"] for name in ("api.eu.example.test", "eu-auth.example.test")}


def _held(monkeypatch: pytest.MonkeyPatch, kind: ScriptedKind) -> tuple[HeldSession, _RecordingSandbox]:
    engine_host = ReachEntry("engine.example.test", (ip_network("93.184.216.34/32"),))
    put_reach_in_force(ReachPolicy(allow_list=(), engine_hosts=(engine_host,), unread_kinds=()))
    monkeypatch.setattr(socket, "getaddrinfo", lookup_answering(_EXAMPLE_ADDRESSES))
    sandbox = _RecordingSandbox()
    sandbox.bind_policy(SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True))
    monkeypatch.setattr(
        compute, "tai42_app", SimpleNamespace(sandboxes=SimpleNamespace(require_sandbox=lambda: sandbox))
    )
    held = HeldSession(
        session_id="s-1",
        hold=Hold("t-1"),
        kind=cast(Any, kind),
        template=AgentTemplate(name="assistant", version=1, kind="neutral-kind", instructions="be brief"),
        record=cast(
            Any,
            SimpleNamespace(
                network="none",
                cpu=None,
                memory_mb=None,
                disk_class=None,
                sandbox_session_id=None,
                owner=_OWNER,
            ),
        ),
    )
    return held, sandbox


@pytest.mark.parametrize("failure_code", ["open_failed", "wake_failed"])
async def test_the_create_s_spec_carries_the_way_hosts_beside_the_engine_hosts(
    ledger_redis: object, monkeypatch: pytest.MonkeyPatch, failure_code: str
) -> None:
    _choosing(monkeypatch, _record("regional", {"region": "eu", "token": "s"}))
    kind = _kind()
    monkeypatch.setattr(kind, "engine_hosts", lambda: ["engine.example.test"])
    held, sandbox = _held(monkeypatch, kind)
    await bring_compute_up(held, failure_code=failure_code)
    (spec,) = sandbox.specs
    assert (spec.engine_hosts, spec.way_hosts) == (
        ["engine.example.test"],
        ["api.eu.example.test", "eu-auth.example.test"],
    )


async def test_an_unread_credential_fails_the_create_refused_with_nothing_created(
    ledger_redis: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    _choosing(monkeypatch, None)
    monkeypatch.setenv(_FALLBACK, "not json")
    held, sandbox = _held(monkeypatch, _kind())
    with pytest.raises(StepFailedError) as failed:
        await bring_compute_up(held, failure_code="open_failed")
    assert (failed.value.code, failed.value.message) == (
        "create_refused",
        f"{_FALLBACK} must be an object {{way, fields}}",
    )
    assert sandbox.specs == []


class _OneConnection:
    """A store holding one connection of the owner's, sealed as it is made, or failing its read with ``failure``."""

    def __init__(self, failure: Exception | None = None) -> None:
        self.failure = failure
        self.held = sealed_connection(_record("regional", {"region": "eu", "token": "s"}))

    async def usable_connections(self, connector_id: str, principal: str) -> list[StoredConnection]:
        if self.failure is not None:
            raise self.failure
        return [self.held]


async def _refused_create(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str, list[SandboxSessionSpec]]:
    held, sandbox = _held(monkeypatch, _kind())
    with pytest.raises(StepFailedError) as failed:
        await bring_compute_up(held, failure_code="open_failed")
    return failed.value.code, failed.value.message, sandbox.specs


@pytest.fixture
def sealing_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("CONNECTORS_KEK", base64.b64encode(bytes(range(32))).decode("ascii"))
    monkeypatch.delenv("CONNECTORS_KEK_PREVIOUS", raising=False)
    reset_all_settings()
    yield
    reset_all_settings()


async def test_a_sign_in_credential_sealed_under_another_key_fails_the_create_refused_with_its_text(
    ledger_redis: object, sealing_key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _OneConnection()
    monkeypatch.setenv("CONNECTORS_KEK", base64.b64encode(bytes(range(32, 64))).decode("ascii"))
    reset_all_settings()
    monkeypatch.setattr(resolver, "token_store", lambda: store)
    assert await _refused_create(monkeypatch) == (
        "create_refused",
        "no key of the CONNECTORS_KEK ring opens this blob: "
        "a wrong CONNECTORS_KEK, a corrupted blob or a blob sealed for another record",
        [],
    )


async def test_a_sign_in_credential_read_without_a_kek_fails_the_create_refused(
    ledger_redis: object, sealing_key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _OneConnection()

    def decrypt(blob: bytes, *, aad: str) -> bytes:
        raise crypto.ConnectorEncryptionConfigError("CONNECTORS_KEK is not set")

    monkeypatch.setattr(resolver, "token_store", lambda: store)
    monkeypatch.setattr(crypto, "decrypt", decrypt)
    assert await _refused_create(monkeypatch) == ("create_refused", "CONNECTORS_KEK is not set", [])


async def test_a_store_error_reading_the_sign_in_credential_fails_the_create_refused(
    ledger_redis: object, sealing_key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _OneConnection(ConnectionError("store unreachable"))
    monkeypatch.setattr(resolver, "token_store", lambda: store)
    assert await _refused_create(monkeypatch) == ("create_refused", "store unreachable", [])
