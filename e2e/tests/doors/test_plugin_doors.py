"""The real plugins' doors on a booted stack: declared by the modules that register their routes,
every route of theirs served, after boot and after a fleet reload.

- ``plugin_doors_users_stack`` mounts the accounts plugin's ``routes_users`` alone: its caller door
  ``plugin:tai42/accounts-postgres`` is served and its public door, whose routes are not mounted,
  is not. The web channel plugin's caller door ``plugin:tai42/channel-web`` is served beside its
  ``channel:web`` door, over its entry-gate, words and settings route modules.
- ``accounts_stack`` mounts both of the accounts plugin's route modules: its caller door and its
  public door ``plugin:tai42/accounts-postgres:public`` are both served.

Each route is answered by the plugin's own handler, and ``POST /api/fleet/reload-config``
re-imports every route module on every worker with nothing refused: the same doors are served and
the same routes answer after it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack

from ._doors_support import served_doors, slug

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:accounts:postgres",
    "mutable",
    "setting:seeded-access-control",
)

_ACCOUNTS_DOOR = "plugin:tai42/accounts-postgres"
_ACCOUNTS_PUBLIC_DOOR = "plugin:tai42/accounts-postgres:public"
_WEB_DOOR = "plugin:tai42/channel-web"

# A stack's boot, then a fleet reload of every worker between two rounds of reads.
_BOOT_AND_RELOAD_SECONDS = 300

_LONG_PASSWORD = "a-password-long-enough-for-any-minimum"


async def _reload_fleet(api: ApiClient) -> None:
    report = await api.post("/api/fleet/reload-config", json={"targets": None}, timeout=60.0)
    assert report["ok"] is True, report


def _assert_identity(served: dict[str, dict[str, Any]], name: str, identity: str) -> None:
    assert name in served, sorted(served)
    assert served[name]["identity"] == identity, served[name]
    assert served[name]["owner"] == name.removeprefix("plugin:").removesuffix(":public"), served[name]


async def _assert_password_route_served(api: ApiClient) -> None:
    """``routes_users`` answers from its own handler: the root key is no account with a password."""
    response = await api.request_raw(
        "PUT",
        "/api/auth/users/me/password",
        json={"current_password": _LONG_PASSWORD, "new_password": _LONG_PASSWORD},
    )
    assert (response.status_code, response.json()) == (400, {"error": "no password set for this account"}), (
        response.text
    )


async def _assert_login_route_served(stack: TaiStack, uniq: Callable[[str], str]) -> None:
    """``routes_login`` answers from its own handler: an unknown account's login is refused."""
    response = await ApiClient(stack.origin()).request_raw(
        "POST", "/api/login/password", json={"email": f"{uniq('nobody')}@e2e.test", "password": _LONG_PASSWORD}
    )
    assert response.status_code == 401, response.text


async def _assert_web_routes_served(api: ApiClient, uniq: Callable[[str], str]) -> None:
    """Each web management route module answers from its own handlers for a fresh identity."""
    identity = slug(uniq, "doors-site")
    gate = await api.get(f"/api/channels/web/gates/{identity}")
    assert gate == {"enabled": False, "codes": []}, gate
    words = await api.request_raw("GET", f"/api/channels/web/words/{identity}")
    assert (words.status_code, words.json()) == (404, {"error": "no words are set for this web route"}), words.text
    settings = await api.request_raw("GET", f"/api/channels/web/settings/{identity}")
    assert (settings.status_code, settings.json()) == (404, {"error": "no settings are set for this web route"}), (
        settings.text
    )


async def _assert_users_mount_serves(api: ApiClient, uniq: Callable[[str], str]) -> None:
    served = await served_doors(api)
    _assert_identity(served, _ACCOUNTS_DOOR, "caller")
    assert _ACCOUNTS_PUBLIC_DOOR not in served, sorted(served)
    _assert_identity(served, _WEB_DOOR, "caller")
    assert "channel:web" in served, sorted(served)
    await _assert_password_route_served(api)
    await _assert_web_routes_served(api, uniq)


async def _assert_both_mounts_serve(stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = stack.api()
    served = await served_doors(api)
    _assert_identity(served, _ACCOUNTS_DOOR, "caller")
    _assert_identity(served, _ACCOUNTS_PUBLIC_DOOR, "public")
    await _assert_password_route_served(api)
    await _assert_login_route_served(stack, uniq)


@pytest.mark.timeout(_BOOT_AND_RELOAD_SECONDS)
@pytest.mark.needs("kind:channels:web")
async def test_a_plugin_door_follows_the_route_modules_a_manifest_mounts(
    plugin_doors_users_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = plugin_doors_users_stack.api()
    await _assert_users_mount_serves(api, uniq)
    await _reload_fleet(api)
    await _assert_users_mount_serves(api, uniq)


@pytest.mark.timeout(_BOOT_AND_RELOAD_SECONDS)
async def test_a_plugin_with_two_identity_sources_serves_a_door_for_each(
    accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    await _assert_both_mounts_serve(accounts_stack, uniq)
    await _reload_fleet(accounts_stack.api())
    await _assert_both_mounts_serve(accounts_stack, uniq)
