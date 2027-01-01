"""The sandbox profiles' doors: the reads in reach, an administrator's create and edit, the owner's acts."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any, ClassVar

import pytest
from starlette.responses import Response
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import SandboxError, SandboxSpecRejectedError
from tai42_contract.sandbox_profiles import SandboxProfile

from tai42_skeleton.app.route_registry.scan import load_all_routes
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.db import owned_rows
from tai42_skeleton.operations import sandbox_profiles as operations
from tai42_skeleton.ownership import check
from tai42_skeleton.routers import sandbox_profiles as router
from tai42_skeleton.sandbox_profiles import ownership, store

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import set_ownership_gate
from .._http_requests import http_request, json_request
from .._http_responses import response_data, response_error, response_json
from ..sandbox.in_memory_provider import InMemorySandbox

NOW = datetime(2030, 1, 1, tzinfo=UTC)
_UNHELD = "the engine cannot hold cpu 0.5"
_NOT_REACHED = "sandbox profile small is not yours or does not exist"


def _profile(name: str, **fields: Any) -> SandboxProfile:
    return SandboxProfile.model_validate(
        {"name": name, "owner": "alice", "idle_seconds": 60, "created_at": NOW, "updated_at": NOW, **fields}
    )


@pytest.fixture(autouse=True)
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, SandboxProfile]:
    """The profiles that stand, the ownership rule on, every owner live and every role reading ``sandbox`` alone."""
    everyone = {"visibility": "shared", "shared_with": "*"}
    profiles = {
        "default": _profile("default", owner="deployment", **everyone),
        "off": _profile("off", enabled=False, **everyone),
        "small": _profile("small", network="none", cpu=0.5, memory_mb=512, disk_class="fast"),
    }

    async def list_profiles() -> list[SandboxProfile]:
        return list(profiles.values())

    async def read_profile(name: str) -> SandboxProfile | None:
        return profiles.get(name)

    async def write_profile_ownership(profile: SandboxProfile) -> bool:
        profiles[profile.name] = profile
        return True

    async def create_profile(profile: SandboxProfile) -> SandboxProfile | None:
        if profile.name in profiles:
            return None
        profiles[profile.name] = profile
        return profile

    async def edit_profile(name: str, values: Mapping[str, Any]) -> SandboxProfile | None:
        if name not in profiles:
            return None
        profiles[name] = profiles[name].rewritten(values)
        return profiles[name]

    async def delete_profile(name: str) -> bool:
        return profiles.pop(name, None) is not None

    async def readable(tags: Collection[str]) -> frozenset[str]:
        return frozenset(tags) & {"sandbox"}

    set_ownership_gate(monkeypatch, enable=True)
    every_owner_live(monkeypatch)
    monkeypatch.setattr(operations, "list_profiles", list_profiles)
    monkeypatch.setattr(operations, "create_profile", create_profile)
    monkeypatch.setattr(operations, "edit_profile", edit_profile)
    monkeypatch.setattr(operations, "delete_profile", delete_profile)
    monkeypatch.setattr(ownership, "read_profile", read_profile)
    monkeypatch.setattr(ownership, "write_profile_ownership", write_profile_ownership)
    monkeypatch.setattr(check, "readable_feature_tags", readable)
    return profiles


class _AskedSandbox(InMemorySandbox):
    """A provider that records each question of the caps and answers it with ``answer``, where one is set."""

    asked: ClassVar[list[tuple[float | None, int | None]]] = []
    answer: ClassVar[SandboxError | None] = None

    async def refuse_unheld_caps(self, *, cpu: float | None, memory_mb: int | None) -> None:
        self.asked.append((cpu, memory_mb))
        if self.answer is not None:
            raise self.answer


@pytest.fixture
def provider(process_app_with_empty_manifest: TaiMCP, monkeypatch: pytest.MonkeyPatch) -> type[_AskedSandbox]:
    """The provider registered with the app for the test, which has been asked nothing."""
    monkeypatch.setattr(_AskedSandbox, "asked", [])
    monkeypatch.setattr(_AskedSandbox, "answer", None)
    monkeypatch.setattr(process_app_with_empty_manifest._sandbox_holder, "_sandbox", None)
    tai42_app.sandboxes.register_sandbox(_AskedSandbox)
    return _AskedSandbox


async def _listed() -> list[dict[str, Any]]:
    return response_data(await router.list_sandbox_profiles(http_request(path="/api/sandbox/profiles")))["items"]


async def _share(name: str, share_with: list[str] | str) -> Response:
    path = f"/api/sandbox/profiles/{name}/share"
    return await router.share_sandbox_profile(json_request("POST", path, body={"with": share_with}, name=name))


async def _unshare(name: str) -> Response:
    return await router.unshare_sandbox_profile(
        json_request("POST", f"/api/sandbox/profiles/{name}/unshare", name=name)
    )


async def _get(name: str) -> Response:
    return await router.get_sandbox_profile(
        http_request(path=f"/api/sandbox/profiles/{name}", path_params={"name": name})
    )


async def _create(**body: Any) -> Response:
    return await router.create_sandbox_profile(json_request("POST", "/api/sandbox/profiles", body=body))


async def _edit(name: str, /, **body: Any) -> Response:
    return await router.edit_sandbox_profile(json_request("PUT", f"/api/sandbox/profiles/{name}", body=body, name=name))


async def _delete(name: str) -> Response:
    return await router.delete_sandbox_profile(json_request("DELETE", f"/api/sandbox/profiles/{name}", name=name))


async def test_the_list_answers_each_profile_with_its_limits_and_whose_it_is() -> None:
    with bound_caller_identity("alice"):
        listed = {item["name"]: item for item in await _listed()}

    assert list(listed) == ["default", "off", "small"]
    assert listed["small"] == {
        "name": "small",
        "description": "",
        "network": "none",
        "cpu": 0.5,
        "memory_mb": 512,
        "disk_class": "fast",
        "idle_seconds": 60,
        "created_at": "2030-01-01T00:00:00Z",
        "updated_at": "2030-01-01T00:00:00Z",
        "owner": "alice",
        "visibility": "private",
        "shared_with": None,
        "enabled": True,
        "transferred_by": None,
        "transferred_at": None,
    }


async def test_another_principal_lists_what_is_shared_with_it_and_enabled() -> None:
    with bound_caller_identity("bob"):
        assert [item["name"] for item in await _listed()] == ["default"]


async def test_a_share_brings_the_profile_into_a_sharee_s_list_and_an_unshare_takes_it_back(
    stored: dict[str, SandboxProfile],
) -> None:
    private = stored["small"]
    with bound_caller_identity("alice"):
        shared = await _share("small", ["bob"])
    assert (shared.status_code, response_data(shared)) == (
        200,
        {"name": "small", "visibility": "shared", "shared_with": ["bob"]},
    )
    with bound_caller_identity("bob"):
        assert [item["name"] for item in await _listed()] == ["default", "small"]
    with bound_caller_identity("alice"):
        unshared = await _unshare("small")
    assert (unshared.status_code, response_data(unshared)) == (
        200,
        {"name": "small", "visibility": "private", "shared_with": None},
    )
    assert stored["small"] == private


async def test_a_sharee_neither_shares_nor_unshares(stored: dict[str, SandboxProfile]) -> None:
    stored["small"] = shared = stored["small"].reshared(["bob"])
    with bound_caller_identity("bob"):
        for refused in (await _share("small", ["carol"]), await _unshare("small")):
            assert (refused.status_code, response_error(refused)) == (404, _NOT_REACHED)
    assert stored["small"] == shared


async def test_a_key_does_not_share_with_everyone(stored: dict[str, SandboxProfile]) -> None:
    with bound_caller_identity("k-alice", owner="alice"):
        refused = await _share("small", "*")
    assert (refused.status_code, stored["small"].visibility) == (403, "private")


async def test_with_no_database_the_list_is_empty_and_a_share_answers_501(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(owned_rows, "component_store_configured", lambda _component: False)
    monkeypatch.setattr(operations, "list_profiles", store.list_profiles)
    monkeypatch.setattr(ownership, "read_profile", store.read_profile)
    with bound_caller_identity("alice"):
        assert await _listed() == []
        assert (await _share("small", ["bob"])).status_code == 501


async def test_one_profile_is_read_by_its_owner_and_its_sharees_alone(stored: dict[str, SandboxProfile]) -> None:
    with bound_caller_identity("alice"):
        listed = {item["name"]: item for item in await _listed()}
        assert response_data(await _get("small")) == listed["small"]
    with bound_caller_identity("bob"):
        assert response_data(await _get("default"))["idle_seconds"] == 60
        refused = await _get("small")
        assert (refused.status_code, response_error(refused)) == (404, _NOT_REACHED)
        disabled = await _get("off")
        assert (disabled.status_code, response_error(disabled)) == (409, "sandbox profile off is disabled")
        absent = await _get("none")
        assert (absent.status_code, response_error(absent)) == (
            404,
            "sandbox profile none is not yours or does not exist",
        )


@pytest.mark.usefixtures("process_app_with_empty_manifest")
async def test_a_profile_is_created_under_the_name_as_typed_its_maker_s_and_private(
    stored: dict[str, SandboxProfile], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_MCP_SANDBOX_EGRESS", "egress")
    with bound_caller_identity("root", is_admin=True):
        created = await _create(
            name="Big_GPU-1", network="internal", cpu=2.5, memory_mb=4096, disk_class="fast", idle_seconds=90
        )
        plain = await _create(name="plain", idle_seconds=30)

    assert (created.status_code, plain.status_code) == (201, 201)
    view = response_data(created)
    assert view == {
        "name": "Big_GPU-1",
        "description": "",
        "network": "internal",
        "cpu": 2.5,
        "memory_mb": 4096,
        "disk_class": "fast",
        "idle_seconds": 90,
        "created_at": view["created_at"],
        "updated_at": view["updated_at"],
        "owner": "root",
        "visibility": "private",
        "shared_with": None,
        "enabled": True,
        "transferred_by": None,
        "transferred_at": None,
    }
    limits = stored["plain"]
    assert (limits.network, limits.cpu, limits.memory_mb, limits.disk_class) == (None, None, None, None)


async def test_a_create_shares_with_whom_it_names_and_with_everyone_never_under_a_key(
    stored: dict[str, SandboxProfile],
) -> None:
    with bound_caller_identity("root", is_admin=True):
        assert (await _create(name="team", idle_seconds=60, **{"with": ["bob"]})).status_code == 201
        assert (await _create(name="open", idle_seconds=60, **{"with": "*"})).status_code == 201
    with bound_caller_identity("k-root", owner="root", is_admin=True):
        refused = await _create(name="keyed", idle_seconds=60, **{"with": "*"})

    assert (stored["team"].shared_with, stored["open"].shared_with) == (["bob"], "*")
    assert refused.status_code == 403
    assert "keyed" not in stored


async def test_a_create_s_refusal_names_its_field_and_stores_nothing(stored: dict[str, SandboxProfile]) -> None:
    before = dict(stored)
    with bound_caller_identity("root", is_admin=True):
        taken = await _create(name="small", idle_seconds=60)
        unlawful = await _create(name="my profile", idle_seconds=60)
        idle = await _create(name="new", idle_seconds=0)
        missing = await _create(name="new")

    assert (taken.status_code, response_json(taken)) == (
        409,
        {"error": "sandbox profile small already exists", "field": "name"},
    )
    assert (unlawful.status_code, response_json(unlawful)) == (
        400,
        {"error": "sandbox profile name my profile must match ^[A-Za-z0-9_-]{1,64}$", "field": "name"},
    )
    assert (idle.status_code, response_json(idle)) == (
        400,
        {"error": "idle_seconds: Input should be greater than 0", "field": "idle_seconds"},
    )
    assert (missing.status_code, response_error(missing)) == (
        400,
        "invalid sandbox profile: idle_seconds: Field required",
    )
    assert stored == before


@pytest.mark.usefixtures("process_app_with_empty_manifest")
async def test_a_network_above_the_ceiling_is_refused_at_the_create_and_the_edit(
    stored: dict[str, SandboxProfile], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_MCP_SANDBOX_EGRESS", "internal")
    before = dict(stored)
    with bound_caller_identity("root", is_admin=True):
        for refused in (
            await _create(name="new", network="egress", idle_seconds=60),
            await _edit("small", network="egress"),
        ):
            assert (refused.status_code, response_json(refused)) == (
                400,
                {"error": "network egress is above the deployment ceiling internal", "field": "network"},
            )
    assert stored == before


async def test_a_cap_the_provider_cannot_hold_is_refused_at_the_create_and_the_edit(
    stored: dict[str, SandboxProfile], provider: type[_AskedSandbox]
) -> None:
    provider.answer = SandboxSpecRejectedError(_UNHELD)
    before = dict(stored)
    with bound_caller_identity("root", is_admin=True):
        for refused in (
            await _create(name="new", cpu=0.5, idle_seconds=60),
            await _edit("default", memory_mb=256),
        ):
            assert (refused.status_code, response_json(refused)) == (400, {"error": _UNHELD})
    assert provider.asked == [(0.5, None), (None, 256)]
    assert stored == before


async def test_an_edit_asks_the_provider_about_the_cap_it_changes_alone(
    stored: dict[str, SandboxProfile], provider: type[_AskedSandbox]
) -> None:
    with bound_caller_identity("root", is_admin=True):
        assert (await _edit("small", cpu=1, memory_mb=512)).status_code == 200
    assert provider.asked == [(1.0, None)]
    assert stored["small"].cpu == 1.0


@pytest.mark.parametrize(
    "values",
    [
        {"description": "kept", "network": "none", "cpu": 0.5, "memory_mb": 512, "disk_class": "fast"},
        {"cpu": None, "memory_mb": 512},
    ],
    ids=["every-value-sent-back", "one-cap-cleared"],
)
async def test_an_edit_that_sets_no_new_cap_asks_the_provider_nothing(
    stored: dict[str, SandboxProfile], provider: type[_AskedSandbox], values: dict[str, Any]
) -> None:
    provider.answer = SandboxSpecRejectedError(_UNHELD)
    small = stored["small"]
    with bound_caller_identity("root", is_admin=True):
        assert (await _edit("small", **values)).status_code == 200
    assert provider.asked == []
    assert stored["small"] == small.rewritten(values)


async def test_a_create_that_names_no_cap_asks_the_provider_nothing(
    stored: dict[str, SandboxProfile], provider: type[_AskedSandbox]
) -> None:
    provider.answer = SandboxSpecRejectedError(_UNHELD)
    with bound_caller_identity("root", is_admin=True):
        assert (await _create(name="plain", idle_seconds=60)).status_code == 201
    assert provider.asked == []
    assert "plain" in stored


async def test_a_cap_saved_while_the_provider_cannot_answer_is_a_503_and_nothing_is_stored(
    stored: dict[str, SandboxProfile], provider: type[_AskedSandbox]
) -> None:
    provider.answer = SandboxError("cannot reach the engine")
    before = dict(stored)
    with bound_caller_identity("root", is_admin=True):
        for failed in (await _create(name="new", cpu=0.5, idle_seconds=60), await _edit("small", cpu=2)):
            assert (failed.status_code, response_json(failed)) == (503, {"error": "cannot reach the engine"})
    assert stored == before


@pytest.mark.usefixtures("process_app_with_empty_manifest")
async def test_with_no_provider_registered_a_cap_is_saved(stored: dict[str, SandboxProfile]) -> None:
    with bound_caller_identity("root", is_admin=True):
        assert (await _create(name="new", cpu=0.5, idle_seconds=60)).status_code == 201
    assert stored["new"].cpu == 0.5


@pytest.mark.usefixtures("process_app_with_empty_manifest")
async def test_an_edit_sets_what_it_holds_clears_a_null_and_keeps_the_rest_whoever_owns_the_profile(
    stored: dict[str, SandboxProfile],
) -> None:
    small, default = stored["small"], stored["default"]
    with bound_caller_identity("root", is_admin=True):
        edited = await _edit("small", cpu=1, memory_mb=None, idle_seconds=120, description=None)
        await _edit("default", idle_seconds=300)

    assert (edited.status_code, response_data(edited)["cpu"]) == (200, 1.0)
    assert stored["small"] == small.rewritten({"cpu": 1.0, "memory_mb": None, "idle_seconds": 120})
    assert stored["default"] == default.rewritten({"idle_seconds": 300})


async def test_an_edit_refuses_a_value_no_profile_holds_a_name_and_a_profile_that_does_not_stand(
    stored: dict[str, SandboxProfile],
) -> None:
    before = dict(stored)
    with bound_caller_identity("root", is_admin=True):
        value = await _edit("small", cpu=0)
        renamed = await _edit("small", name="other")
        absent = await _edit("none", idle_seconds=5)

    assert (value.status_code, response_json(value)) == (
        400,
        {"error": "cpu: Input should be greater than 0", "field": "cpu"},
    )
    assert renamed.status_code == 400
    assert (absent.status_code, response_error(absent)) == (
        404,
        "sandbox profile none is not yours or does not exist",
    )
    assert stored == before


async def test_a_profile_is_deleted_by_its_owner_alone_and_the_default_by_no_person(
    stored: dict[str, SandboxProfile],
) -> None:
    stored["small"] = stored["small"].reshared("*")
    with bound_caller_identity("root", is_admin=True):
        for name in ("small", "default"):
            refused = await _delete(name)
            assert (refused.status_code, response_error(refused)) == (
                404,
                f"sandbox profile {name} is not yours or does not exist",
            )
    with bound_caller_identity("alice"):
        deleted = await _delete("small")
        assert (deleted.status_code, response_data(deleted)) == (200, {"name": "small"})
    assert list(stored) == ["default", "off"]


def test_a_profile_is_made_and_edited_by_an_administrator_alone() -> None:
    actions = {
        (method, meta.path): meta.action
        for meta in load_all_routes()
        if meta.path.startswith("/api/sandbox/profiles")
        for method in meta.methods
    }

    assert actions == {
        ("GET", "/api/sandbox/profiles"): "read",
        ("POST", "/api/sandbox/profiles"): "fenced",
        ("GET", "/api/sandbox/profiles/{name}"): "read",
        ("PUT", "/api/sandbox/profiles/{name}"): "fenced",
        ("DELETE", "/api/sandbox/profiles/{name}"): "write",
        ("POST", "/api/sandbox/profiles/{name}/share"): "write",
        ("POST", "/api/sandbox/profiles/{name}/unshare"): "write",
    }
