"""The held-tool check on an MCP selection change, through every write door.

A write that would stop picking a tool something still uses is refused with a 409 naming
the holders, and a write the check cannot decide because no listing of the server is held
is refused with a 503 (its start is in progress, or this worker has not loaded it) or a 502
(its last start or bind failed); either way nothing is written. The check reads the stored
manifest, the stored presets' active bodies, the registered rename referees and the listing
this worker bound the server from (scripted on the reload admin, or this worker's own), never
the bound set, which holds only the selected tools.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable, Iterator, Mapping
from typing import Any, cast
from unittest.mock import AsyncMock

import mcp
import pytest
import yaml
from tai42_contract.app import tai42_app
from tai42_contract.errors import UnavailableError
from tai42_contract.presets import PresetBody
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app import instance
from tai42_skeleton.backup.sections import _import_env, _import_manifest
from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.config.service.selection_holders import refuse_held_unpicks, unpick_holders
from tai42_skeleton.operations import BadRequestError, ConflictError, UpstreamError
from tai42_skeleton.operations import config as config_ops
from tai42_skeleton.operations import manifest as manifest_ops
from tai42_skeleton.operations import settings_profiles as profile_ops
from tai42_skeleton.operations.holders import JudgedConfig
from tai42_skeleton.operations.reference_graph import StoredPresets
from tai42_skeleton.tools import holder_kinds
from tai42_skeleton.tools.mcp_start import StartId

from .._fakes.bus import FakeBus
from .._fakes.caller_reach import bound_caller
from .._fakes.client_ctx import client_ctx_raising
from .._fakes.owned_records import FixtureRecord, registered_records
from .._fakes.templated_setting import HANDLER_ENV, prompted_settings_registered
from .._worker_bus import enable_bus
from .fake_pipeline import FakeConfigStore, FakeReloadAdmin, _service

# Every door here is exercised for an admin caller, who reads each holder by name.
pytestmark = pytest.mark.usefixtures("admin_caller")

_URL = "https://example.com/mcp"
_TAIL = "remove those references first, or keep those tools picked"
_NOTIFY_MESSAGE = (
    "tool selection of 'acme' cannot unpick 'acme_send' — held by:\n"
    "- preset 'notify' has base tool 'acme_send'\n" + _TAIL
)


def _entry(title: str = "acme", *, include: list[str] | None = None, exclude: list[str] | None = None) -> dict:
    return {
        "title": title,
        "config": {"type": "http", "url": _URL},
        "include": include or [],
        "exclude": exclude or [],
    }


def _holders(error: ConflictError) -> list[dict[str, Any]]:
    return cast("list[dict[str, Any]]", error.extra["holders"])


def _body(base_tool: str) -> PresetBody:
    return PresetBody(base_tool=base_tool, description="d", fixed_kwargs={}, extensions=[])


class _SharedPresets(Mapping[str, FixtureRecord]):
    """An ownership record, enabled and shared with everyone, for each preset body ``world`` stores now."""

    def __init__(self, world: _World) -> None:
        self._world = world

    def __getitem__(self, name: str) -> FixtureRecord:
        if name not in self._world.bodies:
            raise KeyError(name)
        return FixtureRecord(owner="maker", visibility="shared", shared_with="*")

    def __iter__(self) -> Iterator[str]:
        return iter(self._world.bodies)

    def __len__(self) -> int:
        return len(self._world.bodies)


class _World:
    """The stored manifest, env, preset bodies and server listing one test writes against."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, stored_bodies: bool = True) -> None:
        self._monkeypatch = monkeypatch
        self.store = FakeConfigStore(manifest={"mcp": [_entry()]})
        self.bodies: dict[str, PresetBody] = {}
        self.schedules: dict[str, FixtureRecord] = {}
        self.served: dict[str, list[str]] = {"acme": ["acme_send", "acme_read"]}
        self.listing_error: Exception | None = None
        self.admin = FakeReloadAdmin(served=self.served)
        self.bus = FakeBus(origin="serve-test")
        enable_bus(monkeypatch)
        monkeypatch.setattr(instance.app, "_bus", self.bus)
        world = self

        async def list_active_bodies(_facet: Any) -> dict[str, PresetBody]:
            return dict(world.bodies)

        records: dict[str, Mapping[str, FixtureRecord]] = {"schedules": self.schedules}
        if stored_bodies:
            monkeypatch.setattr(type(instance.app.presets), "list_active_bodies", list_active_bodies)
            records["presets"] = _SharedPresets(self)
        registered_records(monkeypatch, records)
        monkeypatch.setattr(ConfigService, "from_app", classmethod(lambda cls: world.service()))

    def service(self) -> ConfigService:
        self.admin._raise_listing = self.listing_error
        service, _admin, _bus = _service(self.store, admin=self.admin, bus=self.bus)
        return service

    def stored(self, title: str = "acme") -> dict:
        return next(entry for entry in self.store.manifest["mcp"] if entry["title"] == title)

    def referee(self, tool: str, kind: str, name: str) -> None:
        holder_kind = _KINDS[kind]
        if holder_kind is holder_kinds.SCHEDULE:
            self.schedules[name] = FixtureRecord(owner="maker", visibility="shared", shared_with="*")

        async def referee(candidates: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
            if tool not in candidates:
                return {}
            return {tool: [holder_kind.holder(name=name, summary=f"{kind} {name!r} uses {tool!r}")]}

        instance.app.tools.register_rename_referee(referee)


_KINDS = {"schedule": holder_kinds.SCHEDULE, "preset": holder_kinds.PRESET}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    """The world with the server's listing scripted on the reload admin, the process app bound on ``tai42_app``."""
    instance.app._rename_referee_registry.reset()
    with tai42_app.bound(instance.app):
        yield _World(monkeypatch)
    instance.app._rename_referee_registry.reset()


_OBJECT = {"type": "object", "properties": {}}
_UNUSABLE = {"type": "object", "properties": {"q": {"anyOf": []}}}


@pytest.fixture
def listing_world(world: _World, monkeypatch: pytest.MonkeyPatch) -> _World:
    """The world whose check reads this worker's own listing of ``acme``, with a start refused."""
    monkeypatch.setattr(world.admin, "served_mcp_names", instance.app.admin.served_mcp_names)
    monkeypatch.setattr(instance.app, "_probe_mcp", AsyncMock(side_effect=AssertionError("a start was launched")))
    return world


def _hold_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    tools = [
        mcp.types.Tool(name=name, inputSchema=schema)
        for name, schema in (("send", _OBJECT), ("read", _OBJECT), ("blob", _UNUSABLE))
    ]
    monkeypatch.setitem(instance.app._mcp_listed_tools, "acme", tools)
    # The bind holds only the selected tools; the check reads the whole listing.
    monkeypatch.setitem(instance.app._mcp_bound_tools, "acme", {"acme_read"})


# -- the write doors -------------------------------------------------------------------------

Door = Callable[[_World, dict], Awaitable[Any]]


async def _tool_filter(world: _World, entry: dict) -> Any:
    # The op the HTTP route and the MCP edge both call.
    return await manifest_ops.set_mcp_tool_filter(entry["title"], entry["include"], entry["exclude"])


async def _set_mcp_config(world: _World, entry: dict) -> Any:
    others = [row for row in world.store.manifest["mcp"] if row["title"] != entry["title"]]
    return await manifest_ops.set_mcp_config([*others, entry])


async def _add_entries_replace(world: _World, entry: dict) -> Any:
    return await manifest_ops.add_mcp_entries([entry], replace=True)


async def _update_manifest(world: _World, entry: dict) -> Any:
    document = copy.deepcopy(world.store.manifest)
    document["mcp"] = [entry if row["title"] == entry["title"] else row for row in document["mcp"]]
    return await manifest_ops.update_manifest(yaml.safe_dump(document))


async def _env_and_change(world: _World, entry: dict) -> Any:
    async def prepare(_stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
        def mutator(document: dict[str, Any]) -> None:
            document["mcp"] = [entry if row["title"] == entry["title"] else row for row in document["mcp"]]

        return {"PICK_NOTE": "x"}, mutator

    return await ConfigService.from_app().apply_env_and_change(prepare)


async def _backup_manifest(world: _World, entry: dict) -> Any:
    document = copy.deepcopy(world.store.manifest)
    document["mcp"] = [entry if row["title"] == entry["title"] else row for row in document["mcp"]]
    return await _import_manifest(document)


DOORS: list[Door] = [
    _tool_filter,
    _set_mcp_config,
    _add_entries_replace,
    _update_manifest,
    _env_and_change,
    _backup_manifest,
]


# The doors that call the config service directly rather than through an operation.
_SERVICE_DOORS: frozenset[Door] = frozenset({_env_and_change, _backup_manifest})


@pytest.fixture(params=DOORS, ids=lambda door: door.__name__.lstrip("_"))
def door(request: pytest.FixtureRequest) -> Door:
    return request.param


# -- the refusal, on every door -------------------------------------------------------------


@pytest.mark.parametrize("change", [{"include": ["acme_read"]}, {"exclude": ["acme_send"]}])
async def test_every_door_refuses_an_unpick_a_preset_holds(world: _World, door: Door, change: dict) -> None:
    world.bodies = {"notify": _body("acme_send")}
    before = copy.deepcopy(world.store.manifest)

    with pytest.raises(ConflictError) as caught:
        await door(world, _entry(**change))

    assert caught.value.message == _NOTIFY_MESSAGE
    assert caught.value.status == 409
    assert [(h["kind"], h["name"]) for h in _holders(caught.value)] == [("preset", "notify")]
    assert world.store.manifest == before
    assert world.store.persisted == []


async def test_every_door_refuses_502_when_the_server_cannot_be_listed(world: _World, door: Door) -> None:
    world.listing_error = ConnectionError("refused at https://alice:hunter2@mcp.example/mcp?token=abc")
    before = copy.deepcopy(world.store.manifest)

    with pytest.raises(UpstreamError) as caught:
        await door(world, _entry(include=["acme_read"]))

    message = caught.value.message
    assert message.startswith("tool selection of 'acme' cannot be checked: the server did not list its tools: ")
    assert "hunter2" not in message
    assert "token=abc" not in message
    assert caught.value.status == 502
    assert world.store.manifest == before


async def test_every_door_checks_against_the_listing_this_worker_bound_from_and_launches_no_start(
    listing_world: _World, door: Door, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_listing(monkeypatch)
    listing_world.bodies = {"notify": _body("acme_send")}
    listing_world.referee("acme_blob", "schedule", "nightly")
    before = copy.deepcopy(listing_world.store.manifest)

    with pytest.raises(ConflictError) as caught:
        await door(listing_world, _entry(include=["acme_read"]))

    assert caught.value.message == _NOTIFY_MESSAGE
    assert listing_world.store.manifest == before
    cast("AsyncMock", instance.app._probe_mcp).assert_not_awaited()


_STARTING = (
    "MCP server 'acme' start still in progress after 3.0s; it continues up to the start budget 15.0s; "
    "it binds once its start lists its tools"
)


@pytest.mark.parametrize(
    ("record", "error", "code", "cause"),
    [
        pytest.param(
            {
                "status": "unavailable",
                "category": "starting",
                "message": _STARTING,
                "http_status": None,
                "start": StartId(),
            },
            UnavailableError,
            "mcp-server-starting",
            _STARTING,
            id="starting",
        ),
        pytest.param(
            {"status": "unavailable", "category": "unreachable", "message": "Connection closed", "http_status": None},
            UpstreamError,
            None,
            "Connection closed",
            id="failed",
        ),
        pytest.param(
            None,
            UnavailableError,
            "mcp-server-not-loaded",
            "MCP server 'acme' is not loaded on this worker; a reload binds it",
            id="not loaded",
        ),
    ],
)
async def test_every_door_with_no_listing_held_refuses_by_the_servers_record(
    listing_world: _World,
    door: Door,
    monkeypatch: pytest.MonkeyPatch,
    record: dict[str, Any] | None,
    error: type[Exception],
    code: str | None,
    cause: str,
) -> None:
    if record is not None:
        monkeypatch.setitem(instance.app._failed_mcps, "acme", record)
    before = copy.deepcopy(listing_world.store.manifest)

    with pytest.raises(error) as caught:
        await door(listing_world, _entry(include=["acme_read"]))

    raised = cast("Any", caught.value)
    assert raised.message == f"tool selection of 'acme' cannot be checked: the server did not list its tools: {cause}"
    assert raised.extra == ({"code": code} if code else {})
    assert listing_world.store.manifest == before
    cast("AsyncMock", instance.app._probe_mcp).assert_not_awaited()


async def test_every_door_refuses_an_invalid_write_400_before_listing_the_server(world: _World, door: Door) -> None:
    # The write is invalid (an unset ``!ENV`` marker) and also unpicks a held tool from a
    # server whose listing fails: the invalid document is refused first, with no listing.
    # The doors that call the config service directly see its ``ValueError``, which an
    # operation answers as a 400.
    world.bodies = {"notify": _body("acme_send")}
    world.listing_error = ConnectionError("refused")
    before = copy.deepcopy(world.store.manifest)
    refusal = ValueError if door in _SERVICE_DOORS else BadRequestError

    with pytest.raises(refusal, match="ACME_UNSET_PICK"):
        await door(world, _entry(include=["acme_read", "!ENV ${ACME_UNSET_PICK}"]))

    assert world.admin.listed == []
    assert world.store.manifest == before


async def test_every_door_writes_an_unpick_nothing_holds(world: _World, door: Door) -> None:
    world.store.manifest = {"mcp": [_entry(include=["acme_send", "acme_read"])]}

    await door(world, _entry(include=["acme_send"]))

    assert world.stored()["include"] == ["acme_send"]
    assert world.admin.listed == []


async def test_a_registered_rename_referee_refuses_the_unpick(world: _World) -> None:
    world.referee("acme_send", "schedule", "nightly")

    with pytest.raises(ConflictError) as caught:
        await _tool_filter(world, _entry(include=["acme_read"]))

    assert caught.value.message == (
        "tool selection of 'acme' cannot unpick 'acme_send' — held by:\n- schedule 'nightly' uses 'acme_send'\n" + _TAIL
    )
    assert world.stored()["include"] == []


async def test_a_role_member_reads_the_holders_its_role_reads_and_a_count_of_the_others(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.bodies = {"notify": _body("acme_send")}
    world.referee("acme_send", "schedule", "nightly")

    with bound_caller(monkeypatch, {"presets": "read"}), pytest.raises(ConflictError) as caught:
        await _tool_filter(world, _entry(include=["acme_read"]))

    assert caught.value.message == (
        "tool selection of 'acme' cannot unpick 'acme_send' — held by:\n"
        "- preset 'notify' has base tool 'acme_send'\n"
        "- schedule: 1 not readable with your role\n"
        f"{_TAIL}; the others need someone with access to 'schedules'"
    )
    assert "nightly" not in caught.value.message + repr(caught.value.extra)
    assert world.store.persisted == []


async def test_a_raising_referee_propagates_and_nothing_is_written(world: _World) -> None:
    async def boom(_tools: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        raise RuntimeError("referee store unreadable")

    instance.app.tools.register_rename_referee(boom)

    with pytest.raises(RuntimeError, match="referee store unreadable"):
        await _tool_filter(world, _entry(include=["acme_read"]))
    assert world.store.persisted == []


async def test_the_states_referee_refuses_a_tool_held_only_by_state_records(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_skeleton.app import tool_referees
    from tai42_skeleton.states import db as states_db
    from tai42_skeleton.states.store import PostgresStatesStore

    async def count(_store: Any, kind: str, names: list[str]) -> dict[str, int]:
        return {"acme_send": 3} if kind == "tool" and "acme_send" in names else {}

    async def outstanding(_store: Any, _keys: list[str]) -> list:
        return []

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    monkeypatch.setattr(PostgresStatesStore, "__init__", lambda self: None)
    monkeypatch.setattr(PostgresStatesStore, "count_records_for_targets", count)
    monkeypatch.setattr(PostgresStatesStore, "outbox_outstanding_on_targets", outstanding)
    instance.app.tools.register_rename_referee(tool_referees._states_referee)

    with pytest.raises(ConflictError) as caught:
        await _tool_filter(world, _entry(include=["acme_read"]))

    assert caught.value.message == (
        "tool selection of 'acme' cannot unpick 'acme_send' — held by:\n"
        "- 3 state records under target tool/acme_send\n" + _TAIL
    )
    assert world.stored()["include"] == []


async def test_the_tool_extensions_map_refuses_an_unpick_of_an_extended_tool(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_skeleton.manifest import Manifest

    extended = {**_entry(), "extensions": {"acme_send": [["ext"]]}}
    world.store.manifest = {"mcp": [extended]}
    world.bodies = {"notify_ext": _body("acme_send_ext")}
    live = Manifest.model_validate({"mcp": [extended]})
    monkeypatch.setattr(instance.app, "_require_live_manifest", lambda: live)

    with pytest.raises(ConflictError) as caught:
        await _tool_filter(world, {**extended, "include": ["acme_read"]})

    assert ("tool extensions", "acme_send") in {(h["kind"], h["name"]) for h in _holders(caught.value)}
    assert world.stored()["include"] == []


async def test_a_write_that_drops_the_extension_entry_of_the_tool_it_unpicks_is_written(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_skeleton.manifest import Manifest

    extended = {**_entry(), "extensions": {"acme_send": [["ext"]]}}
    world.store.manifest = {"mcp": [extended]}
    live = Manifest.model_validate({"mcp": [extended]})
    monkeypatch.setattr(instance.app, "_require_live_manifest", lambda: live)

    await _update_manifest(world, _entry(include=["acme_read"]))

    assert world.stored() == _entry(include=["acme_read"])


# -- a setting naming a tool, judged on the env the write leaves ------------------------------


@pytest.fixture
def setting_world(marker_world: _World, monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    """The marker world with no preset, the handler setting registered and both of ``acme``'s tools served."""

    async def has_tool(_self: Any, name: str) -> bool:
        return name in {"acme_send", "acme_read"}

    marker_world.bodies = {}
    monkeypatch.setattr(type(instance.app.tools), "has_tool", has_tool)
    with prompted_settings_registered():
        yield marker_world


async def test_an_env_write_that_points_a_setting_at_the_tool_it_unpicks_is_refused(setting_world: _World) -> None:
    with pytest.raises(ConflictError) as caught:
        await config_ops.write_env({"ACME_PICK": "acme_read", HANDLER_ENV: json.dumps({"tool": "acme_send"})})

    assert caught.value.message == (
        "tool selection of 'acme' cannot unpick 'acme_send' — held by:\n"
        f"- setting {HANDLER_ENV!r} names 'acme_send' at handler\n" + _TAIL
    )
    assert setting_world.store.env_writes == []


async def test_an_env_write_that_moves_a_setting_off_the_tool_it_unpicks_is_written(setting_world: _World) -> None:
    setting_world.store.env[HANDLER_ENV] = json.dumps({"tool": "acme_send"})

    await config_ops.write_env({"ACME_PICK": "acme_read", HANDLER_ENV: json.dumps({"tool": "acme_read"})})

    assert setting_world.store.env["ACME_PICK"] == "acme_read"
    assert json.loads(setting_world.store.env[HANDLER_ENV]) == {"tool": "acme_read"}


async def test_removing_the_whole_entry_is_not_an_unpick(world: _World) -> None:
    world.bodies = {"notify": _body("acme_send")}
    world.listing_error = TimeoutError("down")

    await manifest_ops.remove_mcp_entry("acme")

    assert world.store.manifest["mcp"] == []
    assert world.admin.listed == []


async def test_a_backup_restore_reports_the_refused_manifest_section_and_applies_the_others(world: _World) -> None:
    from tai42_skeleton.operations import backup as backup_ops

    world.bodies = {"notify": _body("acme_send")}
    document = {
        "version": 1,
        "sections": {"manifest": {"mcp": [_entry(include=["acme_read"])]}, "env": {"OTHER_KEY": "1"}},
    }

    result = await backup_ops.import_backup(document, ["manifest", "env"])
    assert result.ok is False
    assert any("cannot unpick 'acme_send'" in str(error) for error in result.sections["manifest"].errors)
    assert result.sections["env"].errors == []
    assert world.stored()["include"] == []
    assert world.store.env["OTHER_KEY"] == "1"


# -- leaving names ---------------------------------------------------------------------------


async def test_from_every_tool_to_an_include_list_finds_a_served_tool_no_list_names(world: _World) -> None:
    world.served["acme"] = ["acme_send", "acme_read", "acme_write"]
    world.bodies = {"notify": _body("acme_send")}
    world.referee("acme_write", "schedule", "nightly")

    with pytest.raises(ConflictError) as caught:
        await _tool_filter(world, _entry(include=["acme_read"]))

    assert caught.value.message == (
        "tool selection of 'acme' cannot unpick 'acme_send', 'acme_write' — held by:\n"
        "- preset 'notify' has base tool 'acme_send'\n"
        "- schedule 'nightly' uses 'acme_write'\n" + _TAIL
    )
    assert world.admin.listed == ["acme"]


async def test_from_an_exclude_list_to_an_include_list_finds_every_served_leaving_name(world: _World) -> None:
    world.served["acme"] = ["acme_send", "acme_read", "acme_write"]
    world.store.manifest = {"mcp": [_entry(exclude=["acme_read"])]}
    world.bodies = {"notify": _body("acme_send")}
    world.referee("acme_write", "schedule", "nightly")

    with pytest.raises(ConflictError) as caught:
        await _tool_filter(world, _entry(include=["acme_read"]))

    assert "cannot unpick 'acme_send', 'acme_write'" in caught.value.message
    assert {h["name"] for h in _holders(caught.value)} == {"notify", "nightly"}

    world.listing_error = TimeoutError("down")
    with pytest.raises(UpstreamError):
        await _tool_filter(world, _entry(include=["acme_read"]))
    assert world.stored()["exclude"] == ["acme_read"]


async def test_from_every_tool_with_nothing_held_still_needs_the_listing(world: _World) -> None:
    world.listing_error = TimeoutError("down")

    with pytest.raises(UpstreamError, match="tool selection of 'acme' cannot be checked"):
        await _tool_filter(world, _entry(include=["acme_send", "acme_read"]))
    assert world.stored()["include"] == []


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param({"include": ["acme_read"]}, {}, id="all"),
        pytest.param({"include": ["acme_read"]}, {"include": ["acme_read", "acme_send"]}, id="widened"),
        pytest.param({"include": ["acme_send", "acme_read"]}, {"include": ["acme_send"]}, id="unheld-narrowing"),
    ],
)
async def test_a_change_with_no_held_leaving_name_passes_without_a_listing(
    world: _World, before: dict, after: dict
) -> None:
    world.bodies = {"notify": _body("acme_send")}
    world.store.manifest = {"mcp": [_entry(**before)]}
    world.listing_error = TimeoutError("down")

    await _tool_filter(world, _entry(**after))

    assert world.stored()["include"] == after.get("include", [])


async def test_unpicking_an_exclude_named_tool_needs_the_listing(world: _World) -> None:
    world.bodies = {"notify": _body("acme_send")}
    world.listing_error = TimeoutError("down")

    with pytest.raises(UpstreamError):
        await _tool_filter(world, _entry(exclude=["acme_send"]))


# -- held names the listing does not serve -----------------------------------------------


async def test_a_stale_name_the_server_no_longer_serves_passes(world: _World) -> None:
    world.store.manifest = {"mcp": [_entry(include=["acme_send", "acme_old"])]}
    world.bodies = {"notify2": _body("acme_old")}

    await _tool_filter(world, _entry(include=["acme_send"]))

    assert world.stored()["include"] == ["acme_send"]


async def test_another_titles_name_passes_unless_this_server_also_serves_it(world: _World) -> None:
    world.store.manifest = {
        "mcp": [_entry(include=["acme_send", "acme_mail_send"]), _entry("acme_mail")],
    }
    world.served["acme_mail"] = ["acme_mail_send"]
    world.bodies = {"p": _body("acme_mail_send")}

    await _tool_filter(world, _entry(include=["acme_send"]))
    assert world.stored()["include"] == ["acme_send"]

    world.store.manifest["mcp"][0]["include"] = ["acme_send", "acme_mail_send"]
    world.served["acme"] = ["acme_send", "acme_mail_send"]
    with pytest.raises(ConflictError, match="cannot unpick 'acme_mail_send'") as caught:
        await _tool_filter(world, _entry(include=["acme_send"]))
    assert [h["name"] for h in _holders(caught.value)] == ["p"]


async def test_a_branch_name_the_server_does_not_serve_passes(world: _World) -> None:
    world.store.manifest = {"mcp": [{**_entry(include=["acme_send", "acme_send_ext"]), "extensions": {}}]}
    world.bodies = {"b": _body("acme_send_ext")}

    await _tool_filter(world, _entry(include=["acme_send"]))

    assert world.stored()["include"] == ["acme_send"]


async def test_a_prefixed_tool_outside_mcp_passes(world: _World) -> None:
    world.store.manifest = {"mcp": [_entry(include=["acme_send", "acme_report"])]}
    world.bodies = {"r": _body("acme_report")}

    await _tool_filter(world, _entry(include=["acme_send"]))

    assert world.stored()["include"] == ["acme_send"]


async def test_a_held_name_without_the_titles_prefix_is_never_a_leaving_name(world: _World) -> None:
    world.store.manifest = {"mcp": [_entry(include=["acme_send", "other_send"])]}
    world.bodies = {"o": _body("other_send")}
    world.listing_error = TimeoutError("down")

    await _tool_filter(world, _entry(include=["acme_send"]))

    assert world.stored()["include"] == ["acme_send"]
    assert world.admin.listed == []


async def test_an_unusable_schema_tool_the_binder_never_binds_passes(world: _World) -> None:
    # The listing serves only the names the binder can adapt: ``acme_blob`` is not one.
    world.store.manifest = {"mcp": [_entry(include=["acme_send", "acme_blob"])]}
    world.referee("acme_blob", "schedule", "nightly")

    await _tool_filter(world, _entry(include=["acme_send"]))
    assert world.stored()["include"] == ["acme_send"]

    world.store.manifest = {"mcp": [_entry(include=["acme_send", "acme_blob"])]}
    world.listing_error = TimeoutError("down")
    with pytest.raises(UpstreamError):
        await _tool_filter(world, _entry(include=["acme_send"]))


async def test_a_served_name_a_stored_preset_owns_passes(world: _World) -> None:
    world.served["acme"] = ["acme_send", "acme_read", "acme_ping"]
    world.bodies = {"acme_ping": _body("echo")}
    world.referee("acme_ping", "schedule", "nightly")

    await _tool_filter(world, _entry(include=["acme_send", "acme_read"]))

    assert world.stored()["include"] == ["acme_send", "acme_read"]


# -- doors that change the env under an ``!ENV`` selection marker ----------------------------


@pytest.fixture
def marker_world(world: _World, monkeypatch: pytest.MonkeyPatch) -> _World:
    monkeypatch.setenv("ACME_PICK", "acme_send")
    world.store.manifest = {"mcp": [_entry(include=["!ENV ${ACME_PICK}"])]}
    world.store.env = {"ACME_PICK": "acme_send"}
    world.bodies = {"notify": _body("acme_send")}
    return world


async def test_an_env_write_that_repoints_a_selection_marker_is_refused(marker_world: _World) -> None:
    with pytest.raises(ConflictError) as caught:
        await config_ops.write_env({"ACME_PICK": "acme_read"})

    assert caught.value.message == _NOTIFY_MESSAGE
    assert marker_world.store.env_writes == []


async def test_a_backup_env_restore_that_repoints_a_selection_marker_is_refused(marker_world: _World) -> None:
    with pytest.raises(ConflictError, match="cannot unpick 'acme_send'"):
        await _import_env({"ACME_PICK": "acme_read"})
    assert marker_world.store.env_writes == []


async def test_a_secret_marker_written_into_a_selection_list_is_refused(world: _World) -> None:
    world.store.manifest = {"mcp": [_entry(include=["acme_send"])]}
    world.bodies = {"notify": _body("acme_send")}

    with pytest.raises(ConflictError, match="cannot unpick 'acme_send'"):
        await manifest_ops.set_mcp_secret_env(value="acme_read", manifest_pointer="mcp/0/include/0", key="ACME_PICK")
    assert world.store.env_writes == []
    assert world.stored()["include"] == ["acme_send"]


async def test_a_profile_replace_that_repoints_a_selection_marker_is_refused(marker_world: _World) -> None:
    async def save_previous(_env: dict[str, str]) -> None:
        raise AssertionError("snapshotted before the held-tool check")

    with pytest.raises(ConflictError, match="cannot unpick 'acme_send'"):
        await marker_world.service().apply_replace_env({"ACME_PICK": "acme_read"}, save_previous=save_previous)
    assert marker_world.store.env_writes == []


async def test_an_env_write_that_keeps_the_selection_passes_without_a_listing(marker_world: _World) -> None:
    marker_world.listing_error = TimeoutError("down")

    await config_ops.write_env({"OTHER_KEY": "1"})

    assert marker_world.store.env["OTHER_KEY"] == "1"
    assert marker_world.admin.listed == []


# -- the declared errors -------------------------------------------------------------------


@pytest.mark.parametrize(
    "op",
    [
        manifest_ops.set_mcp_tool_filter,
        manifest_ops.set_mcp_config,
        manifest_ops.add_mcp_entries,
        manifest_ops.update_manifest,
        manifest_ops.set_mcp_secret_env,
        config_ops.write_env,
        profile_ops.apply_profile,
    ],
)
def test_each_selection_write_door_declares_409_502_and_503(op: Any) -> None:
    from tai42_skeleton.operations import operation_metadata_of

    declared = set(operation_metadata_of(op).error_classes)
    assert {ConflictError, UpstreamError, UnavailableError} <= declared


# -- the check itself ------------------------------------------------------------------------


async def test_unpick_holders_lists_a_preset_once_when_both_legs_name_it(world: _World) -> None:
    world.referee("acme_send", "preset", "notify")

    holders = await unpick_holders(
        ["acme_send"],
        JudgedConfig(presets=StoredPresets({"notify": _body("acme_send")}), settings_references=(), tool_extensions={}),
    )

    assert [(h.kind, h.name, h.summary) for h in holders["acme_send"]] == [
        ("preset", "notify", "preset 'notify' has base tool 'acme_send'")
    ]


async def test_a_check_over_many_leaving_names_reads_and_walks_each_stored_body_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_skeleton.manifest import Manifest
    from tai42_skeleton.operations import reference_graph

    world.served["acme"] = ["acme_send", "acme_read", "acme_a", "acme_b", "acme_c"]
    world.bodies = {"notify": _body("acme_send"), "n2": _body("echo"), "n3": _body("echo")}
    reads: list[None] = []
    walks: list[str] = []
    list_active_bodies = type(instance.app.presets).list_active_bodies
    preset_references = reference_graph._preset_references

    async def counted_read(facet: Any) -> dict[str, PresetBody]:
        reads.append(None)
        return await list_active_bodies(facet)

    async def counted_walk(name: str, body: PresetBody) -> set[str]:
        walks.append(name)
        return await preset_references(name, body)

    monkeypatch.setattr(type(instance.app.presets), "list_active_bodies", counted_read)
    monkeypatch.setattr(reference_graph, "_preset_references", counted_walk)
    before = Manifest.model_validate({"mcp": [_entry()]})
    after = Manifest.model_validate({"mcp": [_entry(include=["acme_read"])]})

    with pytest.raises(ConflictError) as caught:
        await refuse_held_unpicks(before, after, world.admin.served_mcp_names, {})

    assert caught.value.message == _NOTIFY_MESSAGE
    assert len(reads) == 1
    assert sorted(walks) == ["n2", "n3", "notify"]


async def test_a_check_over_many_leaving_names_asks_each_referee_once(world: _World) -> None:
    from tai42_skeleton.manifest import Manifest

    world.served["acme"] = ["acme_send", "acme_read", "acme_a", "acme_b", "acme_c"]
    asked: list[frozenset[str]] = []

    async def referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        asked.append(names)
        return {
            "acme_b": [
                ReferenceHolder(
                    kind="schedule", tag="schedules", name="nightly", summary="schedule 'nightly' uses 'acme_b'"
                )
            ]
        }

    instance.app.tools.register_rename_referee(referee)
    before = Manifest.model_validate({"mcp": [_entry()]})
    after = Manifest.model_validate({"mcp": [_entry(include=["acme_read"])]})

    with pytest.raises(ConflictError) as caught:
        await refuse_held_unpicks(before, after, world.admin.served_mcp_names, {})

    assert caught.value.message == (
        "tool selection of 'acme' cannot unpick 'acme_b' — held by:\n- schedule 'nightly' uses 'acme_b'\n" + _TAIL
    )
    assert asked == [frozenset({"acme_send", "acme_a", "acme_b", "acme_c"})]


async def test_refuse_held_unpicks_joins_every_refusing_title(world: _World) -> None:
    from tai42_skeleton.manifest import Manifest

    world.served["beta"] = ["beta_send"]
    world.bodies = {"notify": _body("acme_send"), "n2": _body("beta_send")}
    before = Manifest.model_validate({"mcp": [_entry(include=["acme_send"]), _entry("beta", include=["beta_send"])]})
    after = Manifest.model_validate({"mcp": [_entry(include=["acme_x"]), _entry("beta", include=["beta_x"])]})

    with pytest.raises(ConflictError) as caught:
        await refuse_held_unpicks(before, after, world.admin.served_mcp_names, {})

    assert caught.value.message.startswith(
        "tool selection of 'acme' cannot unpick 'acme_send'; tool selection of 'beta' cannot unpick 'beta_send' — "
    )


# -- the HTTP doors, end to end ------------------------------------------------------------


def _http_requests(entry: dict, document: dict) -> list[tuple[str, str, dict]]:
    return [
        ("PUT", "/api/mcp-config/entries/acme/tool-filter", {"include": entry["include"], "exclude": entry["exclude"]}),
        ("POST", "/api/mcp-config", {"mcp": [entry]}),
        ("POST", "/api/mcp-config/entries", {"entries": [entry], "replace": True}),
        ("POST", "/api/manifest/replace", {"manifest_text": yaml.safe_dump({**document, "mcp": [entry]})}),
    ]


@pytest.mark.parametrize("door_index", range(4), ids=["tool-filter", "mcp-config", "entries-replace", "replace"])
def test_each_http_door_answers_409_with_the_holders(world: _World, door_index: int) -> None:
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from tai42_skeleton.middleware.writer_exit import WriterExitMiddleware
    from tai42_skeleton.routers import manifest as router

    world.bodies = {"notify": _body("acme_send")}
    app = Starlette(
        routes=[
            Route("/api/mcp-config/entries/{title}/tool-filter", router.set_mcp_tool_filter, methods=["PUT"]),
            Route("/api/mcp-config", router.set_mcp_config, methods=["POST"]),
            Route("/api/mcp-config/entries", router.add_mcp_entries, methods=["POST"]),
            Route("/api/manifest/replace", router.update_manifest, methods=["POST"]),
        ],
        middleware=[Middleware(WriterExitMiddleware)],
    )
    method, path, body = _http_requests(_entry(include=["acme_read"]), world.store.manifest)[door_index]
    before = copy.deepcopy(world.store.manifest)

    response = TestClient(app).request(method, path, json=body)

    assert response.status_code == 409
    payload = response.json()
    assert payload["error"] == _NOTIFY_MESSAGE
    assert [(h["kind"], h["name"]) for h in payload["holders"]] == [("preset", "notify")]
    assert world.store.manifest == before


# -- no skeleton database ------------------------------------------------------------------


@pytest.fixture
def store_less_world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    """No skeleton database: the stored presets read empty and opening the versioned store fails the test."""
    import tai42_skeleton.versioning.store as store_module

    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)

    forbid_client_ctx = client_ctx_raising(AssertionError, "versioned store opened with no skeleton database")

    monkeypatch.setattr(store_module, "client_ctx", forbid_client_ctx)
    instance.app._rename_referee_registry.reset()
    world = _World(monkeypatch, stored_bodies=False)
    world.store.manifest = {"mcp": [_entry(include=["acme_send", "acme_read"])]}
    yield world
    instance.app._rename_referee_registry.reset()


async def test_with_no_skeleton_database_an_unheld_unpick_is_written(store_less_world: _World) -> None:
    await _tool_filter(store_less_world, _entry(include=["acme_read"]))

    assert store_less_world.stored()["include"] == ["acme_read"]


async def test_with_no_skeleton_database_a_referee_still_refuses(store_less_world: _World) -> None:
    store_less_world.referee("acme_send", "schedule", "nightly")

    with pytest.raises(ConflictError) as caught:
        await _tool_filter(store_less_world, _entry(include=["acme_read"]))

    assert [h["name"] for h in _holders(caught.value)] == ["nightly"]
    assert store_less_world.stored()["include"] == ["acme_send", "acme_read"]
