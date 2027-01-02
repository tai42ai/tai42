"""The tool-metadata routes as thin adapters over the REAL ops + store.

Each handler is driven directly with a built request, live over the true
:class:`PostgresToolMetaStore` running against the stateful fake Postgres (the
``pg`` fixture, whose ``FakeToolMetaPg`` is reused from the store suite). So the
HTTP-edge merge-patch extraction, the blank-display-name refusal, the tri-state
``hidden``, and the folder error→status mapping are exercised end-to-end, not
mocked. Each test runs with the process app bound.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import pytest
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.presets import PresetOwnership
from tai42_contract.presets.errors import PresetNotFoundError

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import tool_meta as ops
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError
from tai42_skeleton.presets.store import PresetStoreView
from tai42_skeleton.routers import tool_meta as router

from .._coroutine_running import run_within
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.mcp_surface import clean_server, presets_and_tools_removed_after
from .._fakes.mounted_deployment import MountedDeployment, deployment
from .._fakes.owned_tools import PRESET_WITH_BRANCH, RELAY, RELAY_TOOLS, bind_preset, serve_relay
from .._fakes.ownership_check import every_role_reads_every_feature, set_ownership_gate
from .._fakes.preset_ownership import store_preset_body
from .._http_requests import json_request
from .._http_responses import response_data, response_error
from ..tool_meta.conftest import FakeToolMetaPg, serve_fake_tool_meta_pg, weather_and_echo_bound

__all__ = ["clean_server", "deployment", "presets_and_tools_removed_after", "weather_and_echo_bound"]

pytestmark = pytest.mark.usefixtures("process_app_bound", "access_control_off", weather_and_echo_bound.__name__)


@pytest.fixture(autouse=True)
def _tool_meta_store_configured(monkeypatch):
    # the tool-meta surface answers OFF with no store configured. These tests
    # exercise the ON feature (a fake DB stands in), so satisfy the presence gate.
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "x")


# -- request / response helpers ----------------------------------------------


def _run(coro_factory: Callable[[], Coroutine[Any, Any, None]]) -> None:
    asyncio.run(coro_factory())


# -- fixtures ----------------------------------------------------------------


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakeToolMetaPg:
    return serve_fake_tool_meta_pg(monkeypatch)


# -- edge helpers ------------------------------------------------------------


async def _create_folder(name: str, parent_id: str | None = None):
    body: dict[str, Any] = {"name": name}
    if parent_id is not None:
        body["parent_id"] = parent_id
    return await router.create_folder(json_request("POST", "/api/tool-meta/folders", body=body))


async def _patch_tool(tool_name: str, body: dict[str, Any]):
    return await router.upsert_tool_meta(
        json_request("PATCH", f"/api/tool-meta/tools/{tool_name}", body=body, tool_name=tool_name)
    )


# -- list --------------------------------------------------------------------


def test_list_returns_folders_and_meta(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        folder = response_data(await _create_folder("root"))
        await _patch_tool("weather", {"display_name": "Weather"})

        listing = response_data(await router.list_tool_meta(json_request("GET", "/api/tool-meta")))
        assert [f["name"] for f in listing["folders"]] == ["root"]
        assert listing["folders"][0]["id"] == folder["id"]
        assert [m["tool_name"] for m in listing["meta"]] == ["weather"]
        assert listing["meta"][0]["display_name"] == "Weather"

    _run(run)


def test_list_leaves_out_the_row_of_a_name_no_tool_holds(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        await _patch_tool("weather", {"display_name": "Weather"})
        await instance.app.tool_meta.store.upsert_meta(
            "uninstalled", display_name="Gone", folder_id=None, tags=[], hidden=None
        )
        assert [row["tool_name"] for row in (await ops.list_tool_meta())["meta"]] == ["weather"]
        assert "uninstalled" in pg.meta

    _run(run)


# -- the caller's reach ------------------------------------------------------


@pytest.mark.usefixtures("versioning_pg", presets_and_tools_removed_after.__name__)
def test_a_private_presets_overlay_row_is_its_owners_alone(pg: FakeToolMetaPg, monkeypatch: pytest.MonkeyPatch) -> None:
    set_ownership_gate(monkeypatch, enable=True)
    every_owner_live(monkeypatch)
    manifest = Manifest.model_validate(
        {"tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["vault"]}]}
    )

    async def body() -> None:
        await store_preset_body("p", "vault", ownership=PresetOwnership(owner="alice").model_dump(mode="json"))
        await instance.app.preset_manager.reload("p")
        with bound_caller_identity("alice"):
            await ops.upsert_tool_meta("p", {"display_name": "Mine"})
            await ops.upsert_tool_meta("vault", {"display_name": "Vault"})
        with bound_caller_identity("bob"):
            assert [row["tool_name"] for row in (await ops.list_tool_meta())["meta"]] == ["vault"]
            refused: list[Callable[[], Coroutine[Any, Any, Any]]] = [
                lambda: ops.upsert_tool_meta("p", {"display_name": "Taken"}),
                lambda: ops.upsert_tool_meta("p", {"displayname": "Taken"}),
                lambda: ops.delete_tool_meta("p"),
            ]
            for act in refused:
                with pytest.raises(NotFoundError, match=r"^unknown tool: p$"):
                    await act()
        with bound_caller_identity("alice"):
            listed = {row["tool_name"]: row["display_name"] for row in (await ops.list_tool_meta())["meta"]}
            assert listed == {"p": "Mine", "vault": "Vault"}
            await ops.delete_tool_meta("p")
        assert set(pg.meta) == {"vault"}

    run_within(instance.app.app_context(manifest), body)


def test_a_write_and_a_delete_over_a_name_no_tool_holds_are_404(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        written = await _patch_tool("absent", {"display_name": "A"})
        deleted = await router.delete_tool_meta(
            json_request("DELETE", "/api/tool-meta/tools/absent", tool_name="absent")
        )
        for resp in (written, deleted):
            assert (resp.status_code, response_error(resp)) == (404, "unknown tool: absent")
        assert pg.meta == {}

    _run(run)


# -- the edit of an owned tool's row -----------------------------------------


async def _refused_on_both_writes(tool_name: str) -> list[str]:
    """The refusal of a write and of a delete of ``tool_name``'s row, each a 404."""
    texts = []
    writes: list[Callable[[], Coroutine[Any, Any, Any]]] = [
        lambda: ops.upsert_tool_meta(tool_name, {"display_name": "Taken"}),
        lambda: ops.delete_tool_meta(tool_name),
    ]
    for write in writes:
        with pytest.raises((NotFoundError, RecordOutOfReachError)) as refused:
            await write()
        assert refused.value.status == 404
        texts.append(str(refused.value))
    return texts


async def _rows_read(caller: str, *, is_admin: bool = False) -> dict[str, dict[str, Any]]:
    """The overlay rows the list answers ``caller``, by tool name."""
    with bound_caller_identity(caller, is_admin=is_admin):
        return {row["tool_name"]: row for row in (await ops.list_tool_meta())["meta"]}


async def _assert_a_disabled_tools_row_is_its_owners(tool_name: str) -> None:
    """Alice reads ``tool_name``'s row whole and a write of one field keeps the others; nobody else reads it."""
    folder = (await ops.create_folder("filed"))["id"]
    with bound_caller_identity("alice"):
        await ops.upsert_tool_meta(tool_name, {"display_name": "Mine", "tags": ["kept"], "folder_id": folder})
    stored = {"display_name": "Mine", "tags": ["kept"], "folder_id": folder}
    row = (await _rows_read("alice"))[tool_name]
    assert {field: row[field] for field in stored} == stored
    with bound_caller_identity("alice"):
        await ops.upsert_tool_meta(tool_name, {"display_name": "Renamed"})
    row = (await _rows_read("alice"))[tool_name]
    assert {field: row[field] for field in stored} == stored | {"display_name": "Renamed"}
    # Bob is a sharee; carol and ada, an administrator, are strangers.
    assert await _rows_read("bob") == await _rows_read("carol") == await _rows_read("ada", is_admin=True) == {}


@pytest.mark.usefixtures("versioning_pg", presets_and_tools_removed_after.__name__)
@pytest.mark.parametrize("tool_name", ["p", "p_exta"])
@pytest.mark.parametrize(("caller", "is_admin"), [("bob", False), ("ada", True)])
def test_a_shared_presets_overlay_row_is_written_by_its_owner_alone(
    pg: FakeToolMetaPg, monkeypatch: pytest.MonkeyPatch, tool_name: str, caller: str, is_admin: bool
) -> None:
    every_role_reads_every_feature(monkeypatch)

    async def body() -> None:
        await bind_preset(visibility="shared", shared_with=["bob", "ada"])
        with bound_caller_identity("alice"):
            await ops.upsert_tool_meta(tool_name, {"display_name": "Mine"})
        with bound_caller_identity(caller, is_admin=is_admin):
            assert [row["tool_name"] for row in (await ops.list_tool_meta())["meta"]] == [tool_name]
            assert await _refused_on_both_writes(tool_name) == ["preset p is not yours or does not exist"] * 2
            assert (await ops.list_tool_meta())["meta"][0]["display_name"] == "Mine"
        with bound_caller_identity("alice"):
            await ops.delete_tool_meta(tool_name)
        assert pg.meta == {}

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), body)


@pytest.mark.usefixtures("versioning_pg", presets_and_tools_removed_after.__name__)
@pytest.mark.parametrize("tool_name", ["p", "p_exta"])
def test_the_owner_of_a_disabled_preset_writes_its_overlay_row(
    pg: FakeToolMetaPg, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    every_role_reads_every_feature(monkeypatch)

    async def body() -> None:
        await bind_preset(visibility="shared", shared_with=["bob"], enabled=False)
        with bound_caller_identity("bob"):
            assert await _refused_on_both_writes(tool_name) == [f"unknown tool: {tool_name}"] * 2
        with bound_caller_identity("alice"):
            assert (await ops.upsert_tool_meta(tool_name, {"tags": ["mine"]}))["tags"] == ["mine"]
            await ops.delete_tool_meta(tool_name)
        assert pg.meta == {}

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), body)


@pytest.mark.usefixtures("versioning_pg", presets_and_tools_removed_after.__name__)
@pytest.mark.parametrize("tool_name", ["p", "p_exta"])
def test_the_owner_of_a_disabled_preset_reads_its_overlay_row(
    pg: FakeToolMetaPg, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    every_role_reads_every_feature(monkeypatch)

    async def body() -> None:
        await bind_preset(visibility="shared", shared_with=["bob"], enabled=False)
        await _assert_a_disabled_tools_row_is_its_owners(tool_name)

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), body)


@pytest.mark.usefixtures("versioning_pg", presets_and_tools_removed_after.__name__)
def test_the_list_reads_the_presets_as_often_for_two_hundred_rows_as_for_two(
    pg: FakeToolMetaPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    every_role_reads_every_feature(monkeypatch)
    reads: list[None] = []
    stored = PresetStoreView.list_presets

    async def counted(view: PresetStoreView) -> Any:
        reads.append(None)
        return await stored(view)

    async def body() -> None:
        counts = []
        for start, stop in ((0, 1), (1, 100)):
            for name in (f"p{number}" for number in range(start, stop)):
                await bind_preset(name, enabled=False)
                with bound_caller_identity("alice"):
                    for tool_name in (name, f"{name}_exta"):
                        await ops.upsert_tool_meta(tool_name, {"tags": ["mine"]})
            with monkeypatch.context() as patched:
                patched.setattr(PresetStoreView, "list_presets", counted)
                reads.clear()
                listed = await _rows_read("alice")
            counts.append((len(listed), len(reads)))
        # The view's read and the edit check's.
        assert counts == [(2, 2), (200, 2)]

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), body)


@pytest.mark.usefixtures("versioning_pg", presets_and_tools_removed_after.__name__)
def test_a_strangers_private_preset_answers_as_a_name_no_tool_holds(
    pg: FakeToolMetaPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    every_role_reads_every_feature(monkeypatch)

    async def body() -> None:
        await bind_preset()
        with bound_caller_identity("ada", is_admin=True):
            for tool_name in ("p", "p_exta", "absent"):
                assert await _refused_on_both_writes(tool_name) == [f"unknown tool: {tool_name}"] * 2

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), body)


@pytest.mark.usefixtures("versioning_pg", presets_and_tools_removed_after.__name__)
def test_a_write_reads_the_one_record_and_is_refused_where_it_is_gone(
    pg: FakeToolMetaPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    every_role_reads_every_feature(monkeypatch)

    async def gone(_view: PresetStoreView, name: str) -> PresetOwnership:
        raise PresetNotFoundError(name)

    async def body() -> None:
        await bind_preset(visibility="shared", shared_with=["bob"])
        with monkeypatch.context() as patched:
            patched.setattr(PresetStoreView, "list_presets", None)
            with bound_caller_identity("alice"):
                await ops.upsert_tool_meta("p", {"tags": ["mine"]})
                await ops.delete_tool_meta("p")
        # The list the view reads still holds the preset, its one-record read no more.
        monkeypatch.setattr(PresetStoreView, "preset_ownership", gone)
        with bound_caller_identity("bob"):
            assert await _refused_on_both_writes("p") == ["preset p is not yours or does not exist"] * 2
        assert pg.meta == {}

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), body)


@pytest.mark.parametrize("tool_name", RELAY_TOOLS)
@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
def test_the_overlay_row_of_a_custom_connectors_tool_is_written_by_its_owner_alone(
    pg: FakeToolMetaPg, monkeypatch: pytest.MonkeyPatch, deployment: MountedDeployment, enabled: bool, tool_name: str
) -> None:
    every_role_reads_every_feature(monkeypatch)
    serve_relay(deployment, visibility="shared", shared_with=["bob", "ada"], enabled=enabled)

    async def body() -> None:
        refusal = f"connector {RELAY} is not yours or does not exist" if enabled else f"unknown tool: {tool_name}"
        for caller, is_admin in (("bob", False), ("ada", True)):
            with bound_caller_identity(caller, is_admin=is_admin):
                assert await _refused_on_both_writes(tool_name) == [refusal] * 2
        with bound_caller_identity("alice"):
            assert (await ops.upsert_tool_meta(tool_name, {"tags": ["mine"]}))["tags"] == ["mine"]
            await ops.delete_tool_meta(tool_name)
        assert pg.meta == {}

    run_within(deployment.serving(), body)


@pytest.mark.parametrize("tool_name", RELAY_TOOLS)
def test_the_owner_of_a_disabled_connector_reads_its_tools_overlay_row(
    pg: FakeToolMetaPg, monkeypatch: pytest.MonkeyPatch, deployment: MountedDeployment, tool_name: str
) -> None:
    every_role_reads_every_feature(monkeypatch)
    serve_relay(deployment, visibility="shared", shared_with=["bob"], enabled=False)

    run_within(deployment.serving(), lambda: _assert_a_disabled_tools_row_is_its_owners(tool_name))


def test_a_strangers_private_connectors_tool_answers_as_a_name_no_tool_holds(
    pg: FakeToolMetaPg, monkeypatch: pytest.MonkeyPatch, deployment: MountedDeployment
) -> None:
    every_role_reads_every_feature(monkeypatch)
    serve_relay(deployment)

    async def body() -> None:
        with bound_caller_identity("ada", is_admin=True):
            for tool_name in (*RELAY_TOOLS, "relay__absent"):
                assert await _refused_on_both_writes(tool_name) == [f"unknown tool: {tool_name}"] * 2

    run_within(deployment.serving(), body)


def test_the_overlay_row_of_an_installed_connectors_tool_is_written_by_whoever_reaches_it(
    pg: FakeToolMetaPg, monkeypatch: pytest.MonkeyPatch, deployment: MountedDeployment
) -> None:
    every_role_reads_every_feature(monkeypatch)

    async def body() -> None:
        with bound_caller_identity("bob"):
            assert (await ops.upsert_tool_meta("acme__send", {"tags": ["kept"]}))["tags"] == ["kept"]
            await ops.delete_tool_meta("acme__send")
        assert pg.meta == {}

    run_within(deployment.serving(), body)


@pytest.mark.usefixtures("versioning_pg", presets_and_tools_removed_after.__name__)
def test_the_overlay_row_of_a_tool_nobody_owns_is_written_by_whoever_reaches_it(
    pg: FakeToolMetaPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    every_role_reads_every_feature(monkeypatch)

    async def body() -> None:
        await bind_preset(visibility="shared", shared_with=["bob", "ada"])
        with bound_caller_identity("bob"):
            assert (await ops.upsert_tool_meta("vault", {"tags": ["kept"]}))["tags"] == ["kept"]
            await ops.delete_tool_meta("vault")
        assert pg.meta == {}

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), body)


# -- overlay merge-patch -----------------------------------------------------


@pytest.mark.parametrize(
    ("patch", "named"),
    [
        ({"displayname": "Weather"}, "unknown field displayname"),
        ({"display_name": "Weather", "tag": ["a"]}, "unknown field tag"),
        ({"display_name": 7}, "display_name: "),
        ({"folder_id": 7}, "folder_id: "),
        ({"tags": "abc"}, "tags: "),
        ({"tags": ["a", 7]}, "tags.1: "),
        ({"tags": None}, "tags: "),
        ({"hidden": "true"}, "hidden: "),
        ({"hidden": 1}, "hidden: "),
        ({"badges": "llm"}, "badges: "),
        ({}, "at least one of"),
    ],
)
def test_a_patch_the_overlay_does_not_know_is_refused_at_both_doors(
    pg: FakeToolMetaPg, patch: dict[str, Any], named: str
) -> None:
    async def run() -> None:
        resp = await _patch_tool("weather", patch)
        assert resp.status_code == 400
        assert named in response_error(resp)
        with pytest.raises(BadRequestError) as exc_info:
            await ops.upsert_tool_meta("weather", patch)
        assert exc_info.value.message == response_error(resp)
        assert pg.meta == {}

    _run(run)


def test_patch_only_display_name_leaves_other_fields(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        # Seed a full row, then patch just the display name.
        await _patch_tool("weather", {"display_name": "Old", "tags": ["a"], "hidden": True})
        row = response_data(await _patch_tool("weather", {"display_name": "New"}))
        assert row["display_name"] == "New"
        # Untouched fields survive the merge-patch.
        assert row["tags"] == ["a"]
        assert row["hidden"] is True

    _run(run)


def test_patch_present_null_clears_field(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        await _patch_tool("weather", {"display_name": "Named"})
        row = response_data(await _patch_tool("weather", {"display_name": None}))
        assert row["display_name"] is None

    _run(run)


def test_patch_tags_array_replaces_set(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        await _patch_tool("weather", {"tags": ["a", "b"]})
        row = response_data(await _patch_tool("weather", {"tags": ["c"]}))
        assert row["tags"] == ["c"]

    _run(run)


def test_patch_badges_array_replaces_set_and_is_independent(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        # Seed tags + badges, then a badges-only patch replaces the badge set while
        # leaving tags untouched (badges and tags are independent overlay sets).
        await _patch_tool("weather", {"tags": ["t"], "badges": ["storage-read", "network"]})
        row = response_data(await _patch_tool("weather", {"badges": ["llm"]}))
        assert row["badges"] == ["llm"]
        assert row["tags"] == ["t"]
        # A present-empty array clears the badge set.
        cleared = response_data(await _patch_tool("weather", {"badges": []}))
        assert cleared["badges"] == []

    _run(run)


def test_patch_badges_not_a_list_is_400(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        resp = await _patch_tool("weather", {"badges": "storage-read"})
        assert resp.status_code == 400
        assert "badges" in response_error(resp)

    _run(run)


@pytest.mark.parametrize("bad", ["storage/read", "Storage", "storage read"])
def test_patch_badge_bad_charset_is_400_at_edge(pg: FakeToolMetaPg, bad: str) -> None:
    # A badge outside TAG_RE (slash, uppercase, space) is refused as a loud 400 at
    # the HTTP edge naming the offender — never a 500 from the record's later
    # re-check inside the store transaction.
    async def run() -> None:
        resp = await _patch_tool("weather", {"badges": [bad]})
        assert resp.status_code == 400
        assert repr(bad) in response_error(resp)
        # The edge refusal fires before any store work — no row was written.
        assert pg.meta == {}

    _run(run)


def test_patch_valid_hyphen_badge_succeeds(pg: FakeToolMetaPg) -> None:
    # The canonical hyphenated badge form is inside TAG_RE and still stores.
    async def run() -> None:
        row = response_data(await _patch_tool("weather", {"badges": ["storage-read"]}))
        assert row["badges"] == ["storage-read"]

    _run(run)


@pytest.mark.parametrize("hidden", [None, True, False])
def test_patch_hidden_tri_state(pg: FakeToolMetaPg, hidden: bool | None) -> None:
    async def run() -> None:
        row = response_data(await _patch_tool("weather", {"hidden": hidden}))
        assert row["hidden"] is hidden

    _run(run)


def test_patch_absent_field_unchanged_across_successive_patches(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        await _patch_tool("weather", {"display_name": "Keep", "tags": ["x"], "hidden": False})
        # A patch touching only tags leaves display_name and hidden intact.
        await _patch_tool("weather", {"tags": ["y"]})
        # A patch touching only hidden leaves display_name and tags intact.
        row = response_data(await _patch_tool("weather", {"hidden": True}))
        assert row["display_name"] == "Keep"
        assert row["tags"] == ["y"]
        assert row["hidden"] is True

    _run(run)


def test_patch_folder_id_places_and_clears(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        folder = response_data(await _create_folder("bucket"))
        placed = response_data(await _patch_tool("weather", {"folder_id": folder["id"]}))
        assert placed["folder_id"] == folder["id"]
        cleared = response_data(await _patch_tool("weather", {"folder_id": None}))
        assert cleared["folder_id"] is None

    _run(run)


def test_patch_unknown_folder_id_is_400(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        resp = await _patch_tool("weather", {"folder_id": "no-such-folder"})
        assert resp.status_code == 400
        assert "does not exist" in response_error(resp)

    _run(run)


# -- blank display_name ------------------------------------------------------


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_blank_display_name_is_400(pg: FakeToolMetaPg, blank: str) -> None:
    async def run() -> None:
        resp = await _patch_tool("weather", {"display_name": blank})
        assert resp.status_code == 400
        assert "display_name" in response_error(resp)

    _run(run)


def test_accepted_display_name_is_stored_stripped(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        row = response_data(await _patch_tool("weather", {"display_name": "  Weather  "}))
        assert row["display_name"] == "Weather"

    _run(run)


# -- overlay delete ----------------------------------------------------------


def test_delete_overlay_is_idempotent(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        await _patch_tool("weather", {"display_name": "W"})
        first = await router.delete_tool_meta(
            json_request("DELETE", "/api/tool-meta/tools/weather", tool_name="weather")
        )
        assert first.status_code == 200
        assert response_data(first)["deleted"] is True
        # Deleting again — no row now — is still a clean 200.
        second = await router.delete_tool_meta(
            json_request("DELETE", "/api/tool-meta/tools/weather", tool_name="weather")
        )
        assert second.status_code == 200
        assert await instance.app.tool_meta.store.get_meta("weather") is None

    _run(run)


# -- folders: happy paths ----------------------------------------------------


def test_folder_create_rename_move_delete_happy_path(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        root = response_data(await _create_folder("root"))
        assert root["parent_id"] is None

        child = response_data(await _create_folder("child", root["id"]))
        assert child["parent_id"] == root["id"]

        renamed = response_data(
            await router.rename_folder(
                json_request(
                    "POST",
                    f"/api/tool-meta/folders/{child['id']}/rename",
                    body={"name": "renamed"},
                    folder_id=child["id"],
                )
            )
        )
        assert renamed["name"] == "renamed"

        moved = response_data(
            await router.move_folder(
                json_request(
                    "POST",
                    f"/api/tool-meta/folders/{child['id']}/move",
                    body={"parent_id": None},
                    folder_id=child["id"],
                )
            )
        )
        assert moved["parent_id"] is None

        deleted = await router.delete_folder(
            json_request("DELETE", f"/api/tool-meta/folders/{child['id']}", folder_id=child["id"])
        )
        assert deleted.status_code == 200
        assert response_data(deleted)["deleted"] is True

    _run(run)


def test_folder_move_cycle_is_400(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        parent = response_data(await _create_folder("parent"))
        child = response_data(await _create_folder("child", parent["id"]))
        resp = await router.move_folder(
            json_request(
                "POST",
                f"/api/tool-meta/folders/{parent['id']}/move",
                body={"parent_id": child["id"]},
                folder_id=parent["id"],
            )
        )
        assert resp.status_code == 400

    _run(run)


def test_folder_delete_non_empty_is_409(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        parent = response_data(await _create_folder("parent"))
        await _create_folder("child", parent["id"])
        resp = await router.delete_folder(
            json_request("DELETE", f"/api/tool-meta/folders/{parent['id']}", folder_id=parent["id"])
        )
        assert resp.status_code == 409

    _run(run)


def test_folder_rename_unknown_is_404(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        resp = await router.rename_folder(
            json_request(
                "POST",
                "/api/tool-meta/folders/no-such/rename",
                body={"name": "x"},
                folder_id="no-such",
            )
        )
        assert resp.status_code == 404

    _run(run)


def test_folder_delete_unknown_is_404(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        resp = await router.delete_folder(json_request("DELETE", "/api/tool-meta/folders/no-such", folder_id="no-such"))
        assert resp.status_code == 404

    _run(run)


def test_folder_duplicate_sibling_is_409(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        await _create_folder("dup")
        resp = await _create_folder("dup")
        assert resp.status_code == 409

    _run(run)


def test_folder_create_unknown_parent_is_400(pg: FakeToolMetaPg) -> None:
    async def run() -> None:
        resp = await _create_folder("orphan", "no-such-parent")
        assert resp.status_code == 400

    _run(run)


# -- OFF state: no overlay store configured ----------------------------


def _off(monkeypatch: pytest.MonkeyPatch) -> None:
    # Force the OFF gate: drop the feature's own password AND the shared default so
    # the fresh-read presence probe answers unconfigured (overrides the autouse ON).
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)


def test_list_off_answers_empty_overlay(monkeypatch: pytest.MonkeyPatch) -> None:
    # With no store the read degrades to the honest empty overlay, no store touched.
    _off(monkeypatch)

    async def run() -> None:
        assert await ops.list_tool_meta() == {"folders": [], "meta": []}

    _run(run)


def test_upsert_off_refuses_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    # A write with no store refuses with a named, machine-readable reason.
    _off(monkeypatch)

    async def run() -> None:
        with pytest.raises(NotSupportedError) as exc_info:
            await ops.upsert_tool_meta("weather", {"display_name": "W"})
        assert exc_info.value.extra["code"] == "tool-meta-not-configured"

    _run(run)


def test_create_folder_off_refuses_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    # A folder create with no store refuses with the same named reason.
    _off(monkeypatch)

    async def run() -> None:
        with pytest.raises(NotSupportedError) as exc_info:
            await ops.create_folder("root")
        assert exc_info.value.extra["code"] == "tool-meta-not-configured"

    _run(run)


def test_rename_folder_off_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    # With no store no folder can exist — the miss is byte-identical to a genuine 404.
    _off(monkeypatch)

    async def run() -> None:
        with pytest.raises(NotFoundError) as exc_info:
            await ops.rename_folder("F", "x")
        assert str(exc_info.value) == "folder 'F' not found"

    _run(run)


def test_move_folder_off_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _off(monkeypatch)

    async def run() -> None:
        with pytest.raises(NotFoundError) as exc_info:
            await ops.move_folder("F", None)
        assert str(exc_info.value) == "folder 'F' not found"

    _run(run)


def test_delete_folder_off_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _off(monkeypatch)

    async def run() -> None:
        with pytest.raises(NotFoundError) as exc_info:
            await ops.delete_folder("F")
        assert str(exc_info.value) == "folder 'F' not found"

    _run(run)


def test_delete_off_is_idempotent_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    # With no store there is no row to drop — the documented idempotent success.
    _off(monkeypatch)

    async def run() -> None:
        assert await ops.delete_tool_meta("weather") == {"tool_name": "weather", "deleted": True}

    _run(run)
