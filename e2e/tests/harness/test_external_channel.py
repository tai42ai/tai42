"""The fake channel item connected on its own page or by a form: the connections stack installs it as its spec
declares it, the studio stack with its form alone offered, its module registers its connector's steps and the page
under the item's mount, and the page asks the account it is not told."""

from __future__ import annotations

import sys

import pytest
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_skeleton.app.importer import import_or_reload_package
from tai42_skeleton.app.mount_map import bind_module, build_mount_map
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.connectors.connection_steps import connection_steps, registrations_fresh

from tai42_e2e.manifests import EXTERNAL_USER_MODULE, build_connections_stack, build_studio_stack
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.variants import resolve_variants
from tai42_e2e_fixtures.connection_steps import CONNECTION_STEPS, EXPIRING_ACCOUNT, FIELD_ALONE_ACCOUNT
from tai42_e2e_kinds.names import (
    EXTERNAL_CHANNEL,
    EXTERNAL_CHANNEL_MODULE,
    EXTERNAL_CONNECTOR,
    EXTERNAL_FORM_FIELD,
    EXTERNAL_FORM_WAY,
    EXTERNAL_WAY,
    EXTERNAL_WAY_SETTING,
)

from ._resources_support import never_booted_resources, with_unserved_medium_stubs

pytestmark = pytest.mark.needs("no-stack")


def test_the_connections_stack_installs_the_item_and_sets_its_way_s_setting() -> None:
    variants = resolve_variants(HarnessSettings(backend="arq", identity="redis", storage="local"))
    config = build_connections_stack(never_booted_resources(), variants)
    (entry,) = [entry for entry in config.manifest["connectors"] if entry["item"] == EXTERNAL_CHANNEL]
    connector = entry["connector"]
    assert (connector["id"], connector["cardinality"]) == (EXTERNAL_CONNECTOR, "many")
    page, form = connector["ways"]
    assert (page["id"], page["setting"]) == (EXTERNAL_WAY, EXTERNAL_WAY_SETTING)
    assert (form["id"], form["credential"]["kind"], "setting" in form) == (EXTERNAL_FORM_WAY, "form", False)
    assert [field["key"] for field in form["credential"]["fields"]] == [EXTERNAL_FORM_FIELD]
    assert config.env[EXTERNAL_WAY_SETTING]
    assert EXTERNAL_CHANNEL_MODULE in config.manifest["channel_modules"]
    (user,) = [row for row in config.manifest["tools"] if row.get("connector") == EXTERNAL_CONNECTOR]
    assert user["module"] == EXTERNAL_USER_MODULE


def test_the_studio_stack_installs_the_item_with_its_form_as_its_one_offered_way() -> None:
    variants = resolve_variants(HarnessSettings(backend="arq", identity="redis", storage="local"))
    config = build_studio_stack(
        with_unserved_medium_stubs(never_booted_resources(studio_dist_path="/tmp/e2e-studio-dist")), variants
    )
    (entry,) = [entry for entry in config.manifest["connectors"] if entry["item"] == EXTERNAL_CHANNEL]
    (offered,) = [way["id"] for way in entry["connector"]["ways"] if "setting" not in way]
    assert offered == EXTERNAL_FORM_WAY
    assert EXTERNAL_WAY_SETTING not in config.env
    (user,) = [row for row in config.manifest["tools"] if row.get("connector") == EXTERNAL_CONNECTOR]
    assert user["module"] == EXTERNAL_USER_MODULE
    assert EXTERNAL_CHANNEL_MODULE in config.manifest["channel_modules"]


@pytest.mark.parametrize(
    ("account", "holds"),
    [
        ("alice", (True, False, [])),
        (f"{EXPIRING_ACCOUNT}alice", (True, True, [])),
        (f"{FIELD_ALONE_ACCOUNT}alice", (False, False, [EXTERNAL_FORM_FIELD])),
    ],
)
async def test_the_account_s_name_says_what_its_credential_holds(
    account: str, holds: tuple[bool, bool, list[str]]
) -> None:
    assert CONNECTION_STEPS.exchange is not None
    made = await CONNECTION_STEPS.exchange(account, {}, {}, None)
    assert (made.access_token is not None, made.expires_at is not None, list(made.fields)) == holds
    assert made.account.identity == account


async def test_the_item_s_module_registers_its_steps_and_every_route_its_spec_declares() -> None:
    async def no_overrides() -> dict[str, dict[str, str]]:
        return {}

    mounts = await build_mount_map([EXTERNAL_CHANNEL_MODULE], [], no_overrides)
    mount = mounts[EXTERNAL_CHANNEL_MODULE]
    assert (mount.item_name, mount.resolved_path("/connect")) == (EXTERNAL_CHANNEL, "/api/e2e-external/connect")
    with tai42_app.bound(TaiMCP(name="e2e-external-channel")), registrations_fresh():
        with bind_module(mount):
            import_or_reload_package(EXTERNAL_CHANNEL_MODULE)
        assert connection_steps(EXTERNAL_CONNECTOR) is CONNECTION_STEPS


@pytest.mark.parametrize(
    ("query", "status", "held"),
    [
        (b"state=s%22%3E1&account=alice", 302, "?state=s%22%3E1&code=alice"),
        (b"state=s%22%3E1", 200, 'name="state" value="s&quot;&gt;1"'),
    ],
)
async def test_the_page_ends_the_flow_with_the_account_it_is_told_and_asks_the_one_it_is_not(
    query: bytes, status: int, held: str
) -> None:
    async def no_overrides() -> dict[str, dict[str, str]]:
        return {}

    mounts = await build_mount_map([EXTERNAL_CHANNEL_MODULE], [], no_overrides)
    with tai42_app.bound(TaiMCP(name="e2e-external-page")), registrations_fresh():
        with bind_module(mounts[EXTERNAL_CHANNEL_MODULE]):
            import_or_reload_package(EXTERNAL_CHANNEL_MODULE)
        page = sys.modules[EXTERNAL_CHANNEL_MODULE].connect_page
        scope = {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "server": ("127.0.0.1", 80),
            "path": "/connect",
            "query_string": query,
            "headers": [],
        }
        answer = await page(Request(scope))
    assert answer.status_code == status
    assert held in (answer.headers["location"] if status == 302 else answer.body.decode())
