"""The per-person settings through the limits doors: the person a principal belongs to, the override, the figures.

The neutral accounts providers own a member of two principals, a member of one, and a member
whose principal the rival provider claims too; a hand-provisioned ``human`` principal is a person
of one; a service principal and the deployment's own are no person's. The counts at the seams
that read the settings are the sessions' and the templates' sets.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_key_for
from tai42_e2e.manifests import LIMITS_NEUTRAL_MEMBERS, LIMITS_RIVAL_MEMBERS
from tai42_e2e.principals import ensure_human, ensure_members_principals
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_json, cli_text, run_tai, table_fields

# The catch-all scope the auth seed registers and maps every non-public route to.
_SCOPE = "e2e-all"

_DEFAULTS = {
    "max_open_sessions": 5,
    "max_agents": 20,
    "max_lifetime_seconds": 604800,
    "idle_shutdown_seconds": 1800,
    "network_reach": "open",
    "environment_reach": "custom",
    "disk_class": None,
}


async def _members_principals(root: ApiClient) -> None:
    for members in (LIMITS_NEUTRAL_MEMBERS, LIMITS_RIVAL_MEMBERS):
        await ensure_members_principals(root, members)


async def _key_of(stack: TaiStack, root: ApiClient, uniq: Callable[[str], str], owner: str) -> ApiClient:
    """A client acting with a fresh key the root mints for ``owner``."""
    created = await root.post(
        "/api/auth/api-keys",
        json={"user_id": uniq("lim-key"), "description": "e2e limits key", "scopes": [_SCOPE], "owner_user_id": owner},
    )
    return ApiClient(stack.origin(stack.port_a), auth_token=created["api_key"])


async def _clear(root: ApiClient, person: str) -> None:
    await root.put(f"/api/limits/{person}", json=dict.fromkeys(_DEFAULTS))


async def test_a_member_s_override_is_one_row_named_by_its_id_or_either_principal(limits_stack: TaiStack) -> None:
    root = limits_stack.api(port=limits_stack.port_a)
    await _members_principals(root)
    await _clear(root, "e2e-lim-two")
    written = await root.put("/api/limits/e2e-lim-pa", json={"max_open_sessions": 2, "network_reach": "tools-only"})
    assert written["person"] == "e2e-lim-two"
    assert written["override"] == {"max_open_sessions": 2, "network_reach": "tools-only"}
    assert written["defaults"] == _DEFAULTS
    for named in ("e2e-lim-two", "e2e-lim-pa", "e2e-lim-pb"):
        read = await root.get(f"/api/limits/{named}")
        assert read["person"] == "e2e-lim-two"
        assert read["override"] == {"max_open_sessions": 2, "network_reach": "tools-only"}
        assert read["defaults"] == _DEFAULTS
        assert read["effective"] == {**_DEFAULTS, "max_open_sessions": 2, "network_reach": "tools-only"}
    other = await root.get("/api/limits/e2e-lim-pc")
    assert (other["person"], other["override"], other["defaults"], other["effective"]) == (
        "e2e-lim-one",
        {},
        _DEFAULTS,
        _DEFAULTS,
    )


async def test_my_limits_are_my_person_s_with_its_network_reach(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = limits_stack.api(port=limits_stack.port_a)
    await _members_principals(root)
    await _clear(root, "e2e-lim-two")
    await root.put("/api/limits/e2e-lim-two", json={"max_agents": 7, "network_reach": "tools-only"})
    as_b = await _key_of(limits_stack, root, uniq, "e2e-lim-pb")
    mine = await as_b.get("/api/me/limits")
    assert mine == {
        "max_open_sessions": {"limit": 5, "used": 0},
        "max_agents": {"limit": 7, "used": 0},
        "max_lifetime_seconds": 604800,
        "idle_shutdown_seconds": 1800,
        "network_reach": "tools-only",
        "environment_reach": "custom",
        "disk_class": None,
    }
    as_c = await _key_of(limits_stack, root, uniq, "e2e-lim-pc")
    assert (await as_c.get("/api/me/limits"))["network_reach"] == "open"


async def test_the_environment_reach_and_the_disk_class_are_written_read_back_and_cleared(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = limits_stack.api(port=limits_stack.port_a)
    await _members_principals(root)
    await _clear(root, "e2e-lim-two")
    settings = {"environment_reach": "base", "disk_class": "fast-ssd"}
    written = await root.put("/api/limits/e2e-lim-pa", json=settings)
    assert (written["override"], written["effective"]) == (settings, {**_DEFAULTS, **settings})
    read = await root.get("/api/limits/e2e-lim-two")
    assert (read["override"], read["effective"]) == (settings, {**_DEFAULTS, **settings})
    as_b = await _key_of(limits_stack, root, uniq, "e2e-lim-pb")
    mine = await as_b.get("/api/me/limits")
    assert (mine["environment_reach"], mine["disk_class"]) == ("base", "fast-ssd")
    cleared = await root.put("/api/limits/e2e-lim-two", json=dict.fromkeys(settings))
    assert (cleared["override"], cleared["effective"]) == ({}, _DEFAULTS)
    mine = await as_b.get("/api/me/limits")
    assert (mine["environment_reach"], mine["disk_class"]) == ("custom", None)


@pytest.mark.needs("cli")
async def test_the_cli_sets_an_override_clears_it_with_default_and_prints_the_person_s_use(
    limits_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    root = limits_stack.api(port=limits_stack.port_a)
    await _members_principals(root)
    await _clear(root, "e2e-lim-two")
    _, token = await mint_key_for(root, uniq, "e2e-lim-pb")
    origin, admin = limits_stack.origin(limits_stack.port_a), limits_stack.auth_token
    assert admin is not None, "the limits stack is seeded with a root key"

    def override(*settings: str) -> dict[str, Any]:
        written = cli_json(run_tai(origin, admin, tmp_path, "limits", "set", "e2e-lim-pb", *settings))
        assert written["person"] == "e2e-lim-two"
        return written["override"]

    def mine() -> dict[str, str]:
        return table_fields(cli_text(run_tai(origin, token, tmp_path, "limits", "me", json_flag=False)))

    counted = ["--max-open-sessions", "2", "--max-agents", "7"]
    timed = ["--max-lifetime-seconds", "3600", "--idle-shutdown-seconds", "60"]
    reaches = ["--network-reach", "tools-only", "--environment-reach", "base"]
    assert override(*counted, *timed, *reaches, "--disk-class", "fast-ssd") == {
        "max_open_sessions": 2,
        "max_agents": 7,
        "max_lifetime_seconds": 3600,
        "idle_shutdown_seconds": 60,
        "network_reach": "tools-only",
        "environment_reach": "base",
        "disk_class": "fast-ssd",
    }
    assert mine() == {
        "max_open_sessions": "0 of 2",
        "max_agents": "0 of 7",
        "max_lifetime_seconds": "3600",
        "idle_shutdown_seconds": "60",
        "network_reach": "tools-only",
        "environment_reach": "base",
        "disk_class": "fast-ssd",
    }

    cleared = [
        "--max-open-sessions",
        "--max-lifetime-seconds",
        "--idle-shutdown-seconds",
        "--network-reach",
        "--environment-reach",
        "--disk-class",
    ]
    assert override(*(word for option in cleared for word in (option, "default"))) == {"max_agents": 7}
    assert override("--max-agents", "default") == {}
    assert mine() == {
        "max_open_sessions": "0 of 5",
        "max_agents": "0 of 20",
        "max_lifetime_seconds": "604800",
        "idle_shutdown_seconds": "1800",
        "network_reach": "open",
        "environment_reach": "custom",
        "disk_class": "",
    }


async def test_two_providers_claiming_one_principal_are_refused(limits_stack: TaiStack) -> None:
    root = limits_stack.api(port=limits_stack.port_a)
    await _members_principals(root)
    refused = await root.get("/api/limits/e2e-lim-pd", expect=503)
    assert refused == {
        "error": "principal e2e-lim-pd is claimed by two accounts providers: neutral-accounts, neutral-accounts-rival"
    }


async def test_a_hand_provisioned_human_is_a_person_of_one_gone_with_its_principal(limits_stack: TaiStack) -> None:
    root = limits_stack.api(port=limits_stack.port_a)
    hand = "e2e-lim-hand"
    await ensure_human(root, hand)
    written = await root.put(f"/api/limits/{hand}", json={"idle_shutdown_seconds": 60})
    assert (written["person"], written["override"]) == (hand, {"idle_shutdown_seconds": 60})
    await root.delete(f"/api/auth/principals/{hand}")
    assert await root.get(f"/api/limits/{hand}", expect=404) == {"error": f"person {hand} does not exist"}
    await ensure_human(root, hand)
    assert (await root.get(f"/api/limits/{hand}"))["override"] == {}
    await root.delete(f"/api/auth/principals/{hand}")


async def test_a_service_principal_and_the_deployment_are_no_person_s(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = limits_stack.api(port=limits_stack.port_a)
    service = (
        await root.post("/api/auth/principals", json={"kind": "service", "display_name": uniq("svc"), "role": "editor"})
    )["user_id"]
    for named in (service, "deployment"):
        assert await root.get(f"/api/limits/{named}", expect=404) == {"error": f"person {named} does not exist"}
        assert await root.put(f"/api/limits/{named}", json={"max_agents": 3}, expect=404) == {
            "error": f"person {named} does not exist"
        }
    as_service = await _key_of(limits_stack, root, uniq, service)
    mine = await as_service.get("/api/me/limits")
    assert mine["network_reach"] == "open"
    assert mine["max_open_sessions"] == {"limit": 5, "used": 0}


@pytest.mark.parametrize(
    ("body", "text"),
    [
        ({"max_open_sessions": 0}, "max_open_sessions must be a positive integer"),
        ({"max_agents": "3"}, "max_agents must be a positive integer"),
        ({"network_reach": "closed"}, "network_reach must be open or tools-only"),
        ({"environment_reach": "open"}, "environment_reach must be base or custom"),
        ({"disk_class": ""}, "disk_class must be a non-empty string"),
        ({"idle_shutdown_seconds": 604801}, "idle_shutdown_seconds cannot exceed max_lifetime_seconds"),
    ],
)
async def test_a_write_the_settings_do_not_admit_is_refused(
    limits_stack: TaiStack, body: dict[str, Any], text: str
) -> None:
    root = limits_stack.api(port=limits_stack.port_a)
    await _members_principals(root)
    await _clear(root, "e2e-lim-one")
    assert await root.put("/api/limits/e2e-lim-one", json=body, expect=400) == {"error": text}
    assert (await root.get("/api/limits/e2e-lim-one"))["override"] == {}


async def test_the_person_doors_are_the_administrator_s(limits_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    root = limits_stack.api(port=limits_stack.port_a)
    await _members_principals(root)
    as_c = await _key_of(limits_stack, root, uniq, "e2e-lim-pc")
    read = await as_c.request_raw("GET", "/api/limits/e2e-lim-pc")
    write = await as_c.request_raw("PUT", "/api/limits/e2e-lim-pc", json={"max_agents": 99})
    assert (read.status_code, write.status_code) == (403, 403)
