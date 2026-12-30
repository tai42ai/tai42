"""Op-level oracles for the manifest read doors.

``list_failed_mcps`` rides the same fan-out shape as a mutation: this worker's list is
its self-entry payload, and ``targets`` may restrict the query to specific workers. The
read ops carry no destructive/reload-gate metadata.
"""

from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from tai42_contract.app import tai42_app

from tai42_skeleton.app.bus import FleetResult, LocalApplyResult, OpOutcome, WorkerResult
from tai42_skeleton.operations import manifest as manifest_ops
from tai42_skeleton.operations import operation_metadata_of
from tai42_skeleton.operations.response_models.manifest import McpStatusSnapshot, PreservedManifestView

from ..._fakes.bus import FakeBus
from .conftest import _Admin, _install, _mount, _mounted, _mounted_custom, _own_custom_connectors


async def test_list_failed_mcps_untargeted_reads_local_and_broadcasts(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(results={"list_failed_mcps": [{"title": "redis", "status": "unavailable"}]})
    bus = _install(monkeypatch, admin=admin)

    result = await manifest_ops.list_failed_mcps()

    # A query rides the same fan-out shape: this worker's list is its self-entry payload.
    assert bus.publish_calls == [
        (
            {"op": "list_failed_mcps"},
            None,
            LocalApplyResult(outcome=OpOutcome.applied, payload=[{"title": "redis", "status": "unavailable"}]),
        )
    ]
    assert result["results"][0]["payload"] == [{"title": "redis", "status": "unavailable"}]


async def test_list_failed_mcps_targeted_to_remote_skips_local(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin(results={"list_failed_mcps": []})
    bus = _install(monkeypatch, admin=admin, bus=FakeBus(remotes=["serve-w1"]))
    bus.remote_payloads["serve-w1"] = []

    result = await manifest_ops.list_failed_mcps(["serve-w1"])

    assert admin.calls == []  # self not targeted → no local read
    assert bus.publish_calls == [({"op": "list_failed_mcps"}, ["serve-w1"], None)]
    assert {r["name"] for r in result["results"]} == {"serve-w1"}


async def test_failed_mounted_servers_are_listed_to_a_caller_whose_reach_holds_their_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [{"title": title, "status": "unavailable"} for title in ("svc", "acme", "zeta")]
    admin = _Admin(results={"list_failed_mcps": rows})
    bus = _install(monkeypatch, admin=admin, bus=FakeBus(remotes=["serve-w1"]))
    bus.remote_payloads["serve-w1"] = rows
    _mount(monkeypatch, _mounted("acme"), _mounted("zeta"), in_reach={"acme"})

    result = await manifest_ops.list_failed_mcps()

    listed = {row["name"]: row["payload"] for row in result["results"]}
    assert listed == {bus.identity.name: rows[:2], "serve-w1": rows[:2]}


async def test_a_failed_custom_connectors_server_is_listed_with_its_name_and_its_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [{"title": title, "status": "unavailable"} for title in ("svc", "acme", "relay_1", "relay_2")]
    bus = _install(
        monkeypatch, admin=_Admin(results={"list_failed_mcps": rows}), bus=FakeBus(remotes=["serve-w1", "serve-w2"])
    )
    bus.remote_payloads |= {"serve-w1": rows, "serve-w2": []}
    relays = [_mounted_custom(each, display_name="Relay") for each in ("relay_1", "relay_2")]
    _mount(monkeypatch, _mounted("acme"), *relays, in_reach={"acme", "relay_1"})
    _own_custom_connectors(
        monkeypatch, {"relay_1": "u-alice", "relay_2": "u-bob"}, {"u-alice": "Alice", "u-bob": "Bob"}
    )

    result = await manifest_ops.list_failed_mcps()

    listed = {row["name"]: row["payload"] for row in result["results"]}
    named = [*rows[:2], {**rows[2], "display_name": "Relay", "owner_display_name": "Alice"}]
    assert listed == {bus.identity.name: named, "serve-w1": named, "serve-w2": []}


async def test_the_status_lists_a_mounted_server_to_a_caller_whose_reach_holds_its_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    health = {"last_success": None, "last_error": None, "consecutive_failures": 0, "failing_since": None}
    failure = {"status": "unavailable", "category": "error", "message": "no", "http_status": None}
    skip = [{"name": "x__send", "reason": "unusable_schema"}]

    def status(*titles: str) -> dict:
        return {
            "bound": {title: [f"{title}__read"] for title in titles},
            "failed": [{"title": title, **failure} for title in titles],
            "skipped": dict.fromkeys(titles, skip),
            "health": dict.fromkeys(titles, health),
        }

    _install(monkeypatch, admin=_Admin(results={"live_mcp_status": status("svc", "acme", "zeta")}))
    _mount(monkeypatch, _mounted("acme"), _mounted("zeta"), in_reach={"acme"})

    answer = await manifest_ops.get_mcp_status()

    assert answer == {**status("svc", "acme"), "custom_connectors": {}}
    assert McpStatusSnapshot.model_validate(answer).model_dump() == answer


async def test_the_status_names_each_custom_connector_it_lists_and_its_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    titles = ("svc", "acme", "relay_1", "relay_2", "relay_3")
    health = {"last_success": None, "last_error": None, "consecutive_failures": 0, "failing_since": None}
    status = {"bound": {}, "failed": [], "skipped": {}, "health": dict.fromkeys(titles, health)}
    _install(monkeypatch, admin=_Admin(results={"live_mcp_status": status}))
    relays = [_mounted_custom(f"relay_{n}", display_name=f"Relay {n}") for n in (1, 2, 3)]
    _mount(monkeypatch, _mounted("acme"), *relays, in_reach={"acme", "relay_1", "relay_2"})
    _own_custom_connectors(
        monkeypatch, {"relay_1": "u-alice", "relay_2": "u-gone", "relay_3": "u-alice"}, {"u-alice": "Alice"}
    )

    answer = await manifest_ops.get_mcp_status()

    # An owner with no principal row goes by its id.
    assert answer["custom_connectors"] == {
        "relay_1": {"display_name": "Relay 1", "owner_display_name": "Alice"},
        "relay_2": {"display_name": "Relay 2", "owner_display_name": "u-gone"},
    }
    assert McpStatusSnapshot.model_validate(answer).model_dump() == answer


async def test_a_worker_that_failed_to_list_keeps_its_own_row(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = WorkerResult(name="serve-w1", outcome=OpOutcome.failed, error="no")
    bus = _install(monkeypatch, admin=_Admin(results={"list_failed_mcps": []}), bus=FakeBus(remotes=["serve-w1"]))

    async def publish(*args, **kwargs) -> FleetResult:
        return FleetResult(op="list_failed_mcps", results=[failed])

    monkeypatch.setattr(bus, "publish", publish)

    result = await manifest_ops.list_failed_mcps()

    assert result["results"] == [failed.model_dump(mode="json")]


def test_read_ops_are_not_destructive() -> None:
    for op in (
        manifest_ops.get_manifest,
        manifest_ops.get_mcp_config_schema,
        manifest_ops.get_mcp_status,
        manifest_ops.list_failed_mcps,
    ):
        meta = operation_metadata_of(op)
        assert meta.destructive is False, meta.name
        assert meta.reload_gated is False, meta.name


class _PreservedStore:
    """A config manager whose preserved read returns the given document, or raises ``FileNotFoundError``."""

    def __init__(self, document: dict | None) -> None:
        self._document = document

    def read_manifest_preserved(self) -> dict:
        if self._document is None:
            raise FileNotFoundError("manifest.yml")
        return deepcopy(self._document)


def _install_preserved(monkeypatch: pytest.MonkeyPatch, document: dict | None) -> None:
    impl = SimpleNamespace(config=SimpleNamespace(config_manager=_PreservedStore(document)))
    monkeypatch.setattr(tai42_app, "_impl", impl)


def test_preserved_view_serves_extension_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXT_TOKEN", "s3cr3t-token-value")
    _install_preserved(
        monkeypatch,
        {
            "extensions_modules": ["pkg.ext"],
            "backend_module": "pkg.backend",
            "tools": [
                {"title": "a", "module": "m", "extensions": {"echo": ["first"]}},
                {"title": "b", "module": "n"},
            ],
            "mcp": [
                {
                    "title": "srv",
                    "config": {"url": "https://x"},
                    "extensions": {
                        "fetch": [["first"], [{"name": "second", "config": {"token": "!ENV ${EXT_TOKEN}"}}]]
                    },
                }
            ],
            "api_tools": {"extensions": {"list_events": ["first"]}},
        },
    )

    view = manifest_ops._preserved_manifest_view()

    assert view["extension_settings"] == {
        "extensions_modules": ["pkg.ext"],
        "backend_module": "pkg.backend",
        "tools": [{"title": "a", "extensions": {"echo": [["first"]]}}],
        "mcp": [
            {
                "title": "srv",
                "extensions": {"fetch": [["first"], [{"name": "second", "config": {"token": "!ENV ${EXT_TOKEN}"}}]]},
            }
        ],
        "api_tools": {"list_events": [["first"]]},
    }
    assert "s3cr3t-token-value" not in json.dumps(view)
    PreservedManifestView.model_validate(view)


def test_preserved_view_empty_store(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_preserved(monkeypatch, None)

    view = manifest_ops._preserved_manifest_view()

    assert view["extension_settings"] == {
        "extensions_modules": [],
        "backend_module": None,
        "tools": [],
        "mcp": [],
        "api_tools": {},
    }


def test_preserved_view_malformed_map_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_preserved(monkeypatch, {"tools": [{"title": "a", "module": "m", "extensions": {"echo": []}}]})

    with pytest.raises(ValidationError, match=r"extensions\['echo'\] must not be empty"):
        manifest_ops._preserved_manifest_view()


def test_preserved_view_entry_without_title_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_preserved(monkeypatch, {"tools": [{"module": "m", "extensions": {"echo": ["first"]}}]})

    with pytest.raises(KeyError, match="title"):
        manifest_ops._preserved_manifest_view()
