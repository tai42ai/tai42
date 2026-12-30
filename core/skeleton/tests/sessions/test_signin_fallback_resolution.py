"""A kind's sign-in fall-back at a session's resolution: handed only as a credential ``{way, fields}`` of its connector.

Where the owner holds no connection of the kind's installed connector and the deployment shares
none, the order reaches the setting; a value that is no credential of that connector refuses the
turn, ``credential_unresolved`` with the setting's name in the text. A connector out of the owner's
reach refuses the turn at the resolver, before the setting is read.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import SecretStr
from tai42_contract.app import tai42_app
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.connectors.store import StoredConnection
from tai42_kit.sessions.credentials import CredentialUnresolvedError

from tai42_skeleton.app import instance
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.connectors.providers import registry as connector_registry
from tai42_skeleton.connectors.runtime import resolver
from tai42_skeleton.sessions.actor import engine
from tai42_skeleton.sessions.actor.engine import resolve_credentials
from tai42_skeleton.sessions.actor.held import HeldSession

from ..operations.sessions._kinds import SIGNIN_CONNECTOR, NeutralKind
from .conftest import held_session

_SETTING = "NEUTRAL_FALLBACK"
_CONNECTOR_ID = "neutral_signin"


@pytest.fixture
def no_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """The owner holds no connection of the connector and the deployment shares none."""

    async def none(connector: str, owner: str) -> ResolvedConnection | None:
        return None

    monkeypatch.setattr(engine, "resolve_signin_connection", none)


@pytest.fixture
def installed() -> Iterator[None]:
    """The kind's sign-in connector installed, its one ``form`` way declaring the field ``token``."""
    connector = ConnectorDescriptor.model_validate(SIGNIN_CONNECTOR)
    with tai42_app.bound(instance.build_app()), connector_registry.registrations_fresh():
        connector_registry.register_connector(
            InstalledConnector(item="signing", plugin="signing", display_name="Signing", connector=connector)
        )
        yield


def _held() -> HeldSession:
    kind = NeutralKind("signing", signin_connector=_CONNECTOR_ID, signin_fallback_setting=_SETTING)
    return held_session(cast(Any, None), kind=kind, record=SimpleNamespace(owner="p-owner"))


@pytest.mark.usefixtures("installed", "no_connection")
async def test_a_credential_of_the_connector_is_handed_under_the_setting_s_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = json.dumps({"way": "form", "fields": {"token": "t-1"}})
    monkeypatch.setenv(_SETTING, value)
    held = _held()

    await resolve_credentials(held, DEPLOYMENT_IDENTITY)

    handed = held.credentials[_SETTING]
    assert isinstance(handed, SecretStr)
    assert handed.get_secret_value() == value
    assert held.credential_record == [{"setting": _SETTING}]


@pytest.mark.usefixtures("installed", "no_connection")
@pytest.mark.parametrize(
    ("value", "refusal"),
    [
        ("t-1", f"{_SETTING} must be an object {{way, fields}}"),
        (json.dumps({"way": "paste", "fields": {"token": "t"}}), f"{_SETTING}: no way paste; the ways are form"),
        (json.dumps({"way": "form", "fields": {}}), f"{_SETTING}: way form requires token"),
        (
            json.dumps({"way": "form", "fields": {"token": "t", "region": "r"}}),
            f"{_SETTING}: region is not a field of way form",
        ),
    ],
)
async def test_a_value_that_is_no_credential_of_the_connector_refuses_naming_the_setting(
    monkeypatch: pytest.MonkeyPatch, value: str, refusal: str
) -> None:
    monkeypatch.setenv(_SETTING, value)
    held = _held()

    with pytest.raises(CredentialUnresolvedError) as refused:
        await resolve_credentials(held, DEPLOYMENT_IDENTITY)

    assert str(refused.value) == refusal
    assert held.credentials == {}


async def test_a_kind_whose_sign_in_connector_is_out_of_reach_is_refused_by_the_resolver_before_its_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def none_usable(connector_id: str, principal: str) -> list[StoredConnection]:
        return []

    monkeypatch.setattr(resolver, "token_store", lambda: SimpleNamespace(usable_connections=none_usable))
    monkeypatch.setenv(_SETTING, json.dumps({"way": "form", "fields": {"token": "t-1"}}))
    held = _held()

    with (
        tai42_app.bound(instance.build_app()),
        connector_registry.registrations_fresh(),
        pytest.raises(CredentialUnresolvedError) as refused,
    ):
        await resolve_credentials(held, DEPLOYMENT_IDENTITY)

    assert str(refused.value) == f"connector {_CONNECTOR_ID} is not yours or does not exist"
    assert held.credentials == {}
