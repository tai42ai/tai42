"""The channel accounts the harness connects: the stacks that install the connectors and set no account, and the acts
that connect an account, find it and name it a channel's default, over a stand-in of the deployment."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from tai42_channel_web.session import session_cookie_name as deployed_cookie_name
from tai42_kit.plugins import load_plugin_spec

from tai42_e2e import StackConfig, StackResources
from tai42_e2e.connections import (
    CHANNEL_CONNECTORS,
    account_connection,
    connect_channel_account,
    connect_channel_accounts,
    connected_account,
    name_default_connection,
    name_default_connections,
)
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import (
    TELEGRAM_BOT_ID,
    TWILIO_FROM,
    build_bridge_stack,
    build_channel_accounts_stack,
    build_channel_stack,
    build_media_bridge_stack,
    build_session_routes_stack,
    build_working_signal_stack,
    channel_account_fields,
    packaged_installed_connector,
)
from tai42_e2e.settings import REAL_SERVICES, HarnessSettings
from tai42_e2e.variants import Variants, resolve_variants
from tai42_e2e.webchat import session_cookie_name
from tai42_e2e_kinds.names import LINE_CHANNEL, LINE_CONNECTOR, LINE_USER_MODULE, TWO_WAY_CHANNEL_CONNECTOR

from .. import conftest as profiles  # noqa: TID252 the profile fixtures under test
from ._resources_support import never_booted_resources, with_unserved_medium_stubs

pytestmark = pytest.mark.needs("no-stack")

_PLUGINS_DIR = Path(__file__).resolve().parents[3] / "plugins"
_VENDORS = sorted(CHANNEL_CONNECTORS)


def _render(build: Callable[[StackResources, Variants], StackConfig]) -> StackConfig:
    resources = with_unserved_medium_stubs(
        never_booted_resources(connectors_kek="kek", connectors_state_hmac_key="hmac")
    )
    return build(resources, resolve_variants(HarnessSettings(backend="arq", identity="redis", storage="local")))


def _connector_ids(config: StackConfig) -> set[str]:
    return {entry["connector"]["id"] for entry in config.manifest["connectors"]}


@pytest.mark.parametrize("channel", _VENDORS)
def test_the_packaged_connector_is_the_plugin_s_own(channel: str) -> None:
    spec = load_plugin_spec(_PLUGINS_DIR / f"channel-{channel}/src/tai42_channel_{channel}/tai-plugin.yml")
    (item,) = [item for item in spec.provides if item.connector is not None]
    installed = packaged_installed_connector(f"tai42_channel_{channel}")
    assert (installed.plugin, installed.item) == (spec.name, item.name)
    assert installed.connector.id == CHANNEL_CONNECTORS[channel]
    assert installed.connector.cardinality == "many"
    assert item.connector is not None
    assert installed.connector.ways == item.connector.ways


@pytest.mark.parametrize("channel", _VENDORS)
def test_an_account_s_fields_are_those_its_paste_way_asks(channel: str) -> None:
    ways = packaged_installed_connector(f"tai42_channel_{channel}").connector.ways
    (paste,) = [way for way in ways if way.id == "paste"]
    assert paste.credential.kind == "form"
    assert channel_account_fields(channel).keys() == {field.key for field in paste.credential.fields}


def test_an_account_s_fields_carry_the_account_named_and_stay_the_same() -> None:
    assert channel_account_fields("twilio") == channel_account_fields("twilio", TWILIO_FROM)
    assert channel_account_fields("twilio", "+15550000001")["from_number"] == "+15550000001"
    assert channel_account_fields("telegram")["bot_token"].startswith(f"{TELEGRAM_BOT_ID}:")
    assert channel_account_fields("telegram", "42")["bot_token"].startswith("42:")
    assert channel_account_fields("slack", "T0ONE") != channel_account_fields("slack", "T0TWO")


@pytest.mark.parametrize("channel", _VENDORS)
def test_a_real_account_s_fields_are_the_operator_s(monkeypatch: pytest.MonkeyPatch, channel: str) -> None:
    monkeypatch.setenv("TAI_E2E_REAL", channel)
    for name in REAL_SERVICES[channel].required_env:
        monkeypatch.setenv(name, f"operator {name}")
    fields = channel_account_fields(channel, "an account of the harness")
    assert all(value.startswith("operator ") for value in fields.values())


@pytest.mark.parametrize(
    ("build", "connectors"),
    [
        (build_channel_stack, {"telegram", "slack_bot", "twilio"}),
        (build_bridge_stack, {"twilio", "whatsapp"}),
        (build_working_signal_stack, {"twilio", "whatsapp"}),
        (build_media_bridge_stack, {"telegram", "slack_bot", "twilio", "whatsapp"}),
        (build_channel_accounts_stack, {LINE_CONNECTOR, TWO_WAY_CHANNEL_CONNECTOR}),
    ],
)
def test_a_stack_installs_its_channels_connectors_and_sets_no_account(
    build: Callable[[StackResources, Variants], StackConfig], connectors: set[str]
) -> None:
    config = _render(build)
    assert _connector_ids(config) == connectors
    assert {"tai42_skeleton.routers.connections", "tai42_skeleton.routers.connectors"} <= {
        *config.manifest["routers_modules"]
    }
    assert (config.env["CONNECTORS_KEK"], config.env["CONNECTORS_STATE_HMAC_KEY"]) == ("kek", "hmac")
    values = {value for channel in _VENDORS for value in channel_account_fields(channel).values()}
    assert not values & set(config.env.values())
    # A setting the environment itself sets is refused at the env door.
    assert not [name for name in config.env if name.endswith("_DEFAULT_CONNECTION")]


def test_the_accounts_stack_signs_people_in_and_loads_the_tool_using_a_line() -> None:
    config = _render(build_channel_accounts_stack)
    assert config.auth
    assert "tai42_accounts_postgres" in config.manifest["lifecycle_modules"]
    (user,) = [row for row in config.manifest["tools"] if row.get("connector") == LINE_CONNECTOR]
    assert user["module"] == LINE_USER_MODULE


def test_the_session_routes_stack_installs_the_line_channel() -> None:
    assert LINE_CHANNEL in {entry["item"] for entry in _render(build_session_routes_stack).manifest["connectors"]}


@pytest.mark.parametrize("identity", ["e2e-web-site", "дом"])
def test_the_session_cookie_is_the_one_the_deployment_sets(identity: str) -> None:
    assert session_cookie_name(identity) == deployed_cookie_name(False, identity)


class _Deployment(ApiClient):
    """The connect, list and env doors of a deployment that keeps what it is sent."""

    def __init__(self, outcome: str = "applied") -> None:
        super().__init__("http://deployment.test")
        self.connections: list[dict[str, Any]] = []
        self.started: list[dict[str, Any]] = []
        self.env_writes: list[dict[str, str]] = []
        self._outcome = outcome

    async def request_raw(self, method: str, path: str, *, json: Any = None, **_: Any) -> httpx.Response:
        return httpx.Response(200, json={"data": self._answer(method, path, json)})

    def _answer(self, method: str, path: str, body: Any) -> dict[str, Any]:
        match method, path:
            case "GET", "/api/connections":
                return {"items": self.connections}
            case "POST", "/api/connections/start":
                self.started.append(body)
                record = {
                    "connector_id": body["connector_id"],
                    "connection_id": f"connection-{len(self.started)}",
                    "account_identity": body["fields"].get("from_number", "an account"),
                }
                self.connections.append(record)
                return record
            case "POST", "/api/config/env":
                self.env_writes.append(body["env"])
                return {"fanout": {"mode": "fleet", "results": [{"name": "worker", "outcome": self._outcome}]}}
        raise AssertionError(f"no door answers {method} {path}")


async def test_an_account_is_connected_with_its_fields_under_the_paste_way() -> None:
    deployment = _Deployment()
    record = await connect_channel_account(deployment, "slack")
    assert record["connection_id"] == "connection-1"
    assert deployment.started == [
        {"connector_id": "slack_bot", "way": "paste", "fields": channel_account_fields("slack")}
    ]


async def test_the_accounts_of_a_channel_that_are_one_are_connected_once_and_its_first_is_answered() -> None:
    deployment = _Deployment()
    first = await connect_channel_accounts(
        deployment, {"twilio": ("+15550000001", "+15550000002", "+15550000001"), "telegram": (None,)}
    )
    assert first == {"twilio": "connection-1", "telegram": "connection-3"}
    assert [body["fields"].get("from_number") for body in deployment.started] == ["+15550000001", "+15550000002", None]


async def test_an_account_is_found_by_its_standing_connection_and_connected_where_none_stands() -> None:
    deployment = _Deployment()
    with pytest.raises(AssertionError, match=r"no connection of twilio stands for \+15550000001"):
        await account_connection(deployment, "twilio", "+15550000001")
    made = await connected_account(deployment, "twilio", "+15550000001")
    assert await connected_account(deployment, "twilio", "+15550000001") == made
    assert await account_connection(deployment, "twilio", "+15550000001") == made
    assert len(deployment.started) == 1


async def test_a_channel_s_default_connection_is_named_through_the_env_door() -> None:
    deployment = _Deployment()
    await name_default_connection(deployment, LINE_CHANNEL, "connection-1")
    await name_default_connections(deployment, {"telegram": "connection-2", "slack": "connection-3"})
    assert deployment.env_writes == [
        {"CHANNEL_E2E_LINE_CHANNEL_DEFAULT_CONNECTION": "connection-1"},
        {
            "CHANNEL_TELEGRAM_DEFAULT_CONNECTION": "connection-2",
            "CHANNEL_SLACK_DEFAULT_CONNECTION": "connection-3",
        },
    ]


async def test_a_default_connection_a_worker_did_not_take_fails() -> None:
    with pytest.raises(AssertionError, match="refused"):
        await name_default_connection(_Deployment(outcome="refused"), "twilio", "connection-1")


class _BootedStack:
    """A booted stack whose every replica is ``deployment``."""

    port_a = 0

    def __init__(self, deployment: _Deployment) -> None:
        self._deployment = deployment

    def api(self, *, port: int) -> _Deployment:
        return self._deployment


@pytest.fixture(scope="module", params=["", *_VENDORS], ids=lambda real: real or "none")
def infra(request: pytest.FixtureRequest) -> Iterator[list[_Deployment]]:
    """The deployments the bridge profiles boot, in order, with one channel real or none."""
    booted: list[_Deployment] = []

    @contextlib.contextmanager
    def boot(*_: Any, **__: Any) -> Iterator[tuple[_BootedStack, str]]:
        booted.append(_Deployment())
        yield _BootedStack(booted[-1]), "a root token"

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TAI_E2E_REAL", request.param)
        for name in REAL_SERVICES[request.param].required_env if request.param else ():
            patch.setenv(name, f"operator {name}")
        patch.setattr(profiles, "boot_seeded_stack", boot)
        yield booted


@pytest.mark.parametrize(
    ("default_accounts", "channels"),
    [
        ("bridge_default_accounts", ("twilio", "whatsapp")),
        ("whatsapp_bare_default_accounts", ("twilio", "whatsapp")),
        ("media_bridge_default_accounts", ("twilio", "whatsapp", "telegram", "slack")),
    ],
)
def test_each_channel_s_default_is_the_first_account_the_boot_connected(
    infra: list[_Deployment], request: pytest.FixtureRequest, default_accounts: str, channels: tuple[str, ...]
) -> None:
    request.getfixturevalue(default_accounts)
    deployment = infra[-1]
    first = {
        channel: next(made for made in deployment.connections if made["connector_id"] == CHANNEL_CONNECTORS[channel])
        for channel in channels
    }
    assert deployment.env_writes == [
        {f"CHANNEL_{channel.upper()}_DEFAULT_CONNECTION": made["connection_id"] for channel, made in first.items()}
    ]
