"""Unit oracles for :class:`~tai42_skeleton.config.service.ConfigService` — the manifest
document doors: ``apply_change`` (read-modify-write) and ``apply_replace`` (whole-document),
and the secret seal that keeps a resolved ``!ENV`` secret from ever baking to disk.

Each test drives the service against a fake config store (the transactional seams), a fake
reload admin, and a fake worker bus, asserting the pipeline validates on the RESOLVED
projection and rejects before any persist, that the mutator is pure / re-runnable, that
``apply_replace`` validates BEFORE it persists, and that a resolved round-trip restores the
operator's marker (or is refused when the secret is stranded).
"""

from __future__ import annotations

import copy
from typing import Any, cast

import jsonschema
import pytest
from tai42_kit.utils.data import dump_manifest, parse_manifest_expanded
from tai42_kit.utils.data.json_schema_util import JsonSchemaValidationError

from tai42_skeleton.app import epoch as epoch_module
from tai42_skeleton.app import instance
from tai42_skeleton.app.boot_rules import BackendNeedsBusError
from tai42_skeleton.app.bus import OpOutcome
from tai42_skeleton.config.errors import ManifestSchemaError
from tai42_skeleton.config.secret_seal import ResolvedSecretError
from tai42_skeleton.config.service.serving_side import ServingSideChecks
from tai42_skeleton.manifest.refusals import InvalidManifestError
from tai42_skeleton.operations._broadcast import apply_response
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.tools.binding.errors import ExtensionComboRefusedError
from tai42_skeleton.tools.binding.surface import bump_tool_surface_generation

from .._deployment_env import recapture_deployment_env
from .._exception_chain import exception_chain
from .._fakes.bus import FakeBus
from .._fakes.combo_check_app import booted_check_app, factory_calls
from .._fakes.mcp_surface import clean_server
from .._worker_bus import disable_bus, enable_bus
from .fake_pipeline import FakeConfigStore, FakeLiveSurfaceChecks, FakeReloadAdmin, RetryingConfigStore, _service

# ---------------------------------------------------------------------------
# apply_change
# ---------------------------------------------------------------------------


async def test_apply_change_mutates_validates_persists_reloads_broadcasts(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, admin, bus = _service(store)

    def add_server(document: dict[str, Any]) -> None:
        document["mcp"] = [*document.get("mcp", []), {"title": "srv", "config": {"url": "http://x"}}]

    result = await service.apply_change(add_server)

    # Persisted the mutated document exactly once, then reloaded locally, then
    # broadcast the reload to the WHOLE fleet with the local result as `local`.
    assert store.persisted == [{"mcp": [{"title": "srv", "config": {"url": "http://x"}}]}]
    assert admin.calls == 1
    assert len(bus.publish_calls) == 1
    op, targets, local = bus.publish_calls[0]
    assert op == {"op": "reload_config"}
    assert targets is None
    assert local is not None
    assert local.outcome == OpOutcome.applied
    # ApplyResult carries the persisted document, the local reload result, and the report.
    assert result.document == {"mcp": [{"title": "srv", "config": {"url": "http://x"}}]}
    assert result.local == {"status": "ok", "env_keys": 0, "awaiting_respawn": []}
    assert result.fleet.op == "reload_config"
    assert result.fleet.ok is True


async def test_apply_result_fanout_is_the_apply_response_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    # fleet_fanout reads the process bus origin to decide local-only vs fleet, so drive
    # the pipeline through that same bus (installed as instance.app.bus) — the value the
    # connector writers thread must equal exactly what apply_response embeds.
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    bus = FakeBus(origin="serve-test", remotes=["serve-w1"])
    monkeypatch.setattr(instance.app, "_bus", bus)
    service, _admin, _bus = _service(store, bus=cast("Any", bus))

    result = await service.apply_replace({"mcp": []})

    assert result.fanout == apply_response(result)["fanout"]
    assert result.fanout["mode"] == "fleet"
    assert {r["name"] for r in result.fanout["results"]} == {"serve-test", "serve-w1"}


async def test_apply_change_invalid_manifest_raises_with_nothing_persisted(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, admin, bus = _service(store)

    def break_manifest(document: dict[str, Any]) -> None:
        document["tools"] = "not-a-list"  # fails Manifest schema validation

    with pytest.raises(ManifestSchemaError):
        await service.apply_change(break_manifest)

    # Validation rejected the mutated document before the transaction ran: nothing persisted, no reload,
    # no broadcast.
    assert store.persisted == []
    assert store.manifest == {"mcp": []}
    assert admin.calls == 0
    assert bus.publish_calls == []


async def test_apply_change_refuses_an_unknown_nested_key_naming_it(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, admin, bus = _service(store)

    def misspell(document: dict[str, Any]) -> None:
        document["mcp"] = [{"title": "srv", "config": {"url": "http://x", "header": {"X-Key": "v"}}}]

    with pytest.raises(ManifestSchemaError, match=r"^unknown field mcp\.0\.config\.header$"):
        await service.apply_change(misspell)

    assert store.persisted == []
    assert admin.calls == 0
    assert bus.publish_calls == []


async def test_apply_replace_refuses_an_unknown_nested_key_naming_the_section(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, admin, bus = _service(store)

    with pytest.raises(ManifestSchemaError, match=r"^unknown field api_tools\.expose_destrutive$"):
        await service.apply_replace({"api_tools": {"expose_destrutive": False}})

    assert store.persisted == []
    assert admin.calls == 0
    assert bus.publish_calls == []


async def test_apply_replace_refuses_a_curation_naming_no_face_before_anything_persists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, admin, bus = _service(store)

    with pytest.raises(ValueError, match=r"^api_tools\.include\.0: no operation face has this name"):
        await service.apply_replace({"api_tools": {"include": ["ghost"]}})

    assert store.manifest == {"mcp": []}
    assert store.persisted == []
    assert admin.calls == 0
    assert bus.publish_calls == []


def _assert_value_free(exc: pytest.ExceptionInfo[ManifestSchemaError], *values: str) -> None:
    text = str(exc.value)
    assert "input_value=" not in text
    assert "errors.pydantic.dev" not in text
    for value in values:
        assert value not in text


async def test_apply_replace_names_a_missing_field_never_its_resolved_value(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    monkeypatch.setenv("TOKEN", _TOKEN)
    store = FakeConfigStore(manifest={"mcp": []})
    service, admin, _bus = _service(store)
    document = {"mcp": [{"config": {"url": "http://x", "headers": {"Authorization": "!ENV ${TOKEN}"}}}]}

    with pytest.raises(ManifestSchemaError, match=r"^mcp\.0\.title: Field required$") as exc:
        await service.apply_replace(document)

    _assert_value_free(exc, _TOKEN)
    assert store.persisted == []
    assert admin.calls == 0


async def test_a_value_its_yaml_tag_does_not_take_is_refused_without_the_value(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    monkeypatch.setenv("TOKEN", _TOKEN)
    store = FakeConfigStore(manifest={"mcp": []})
    service, admin, _bus = _service(store)
    config = {"url": "http://x", "timeout": "!ENV tag:yaml.org,2002:int ${TOKEN}"}

    with pytest.raises(InvalidManifestError) as exc:
        await service.apply_replace({"mcp": [{"title": "srv", "config": config}]})

    assert str(exc.value) == "the manifest holds a value its YAML tag does not take (ValueError)"
    assert exc.value.__suppress_context__
    assert store.persisted == []
    assert admin.calls == 0


async def test_apply_replace_names_a_tools_row_with_an_unknown_key(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, _admin, _bus = _service(store)

    with pytest.raises(ManifestSchemaError, match=r"^unknown field tools\.0\.modul$") as exc:
        await service.apply_replace({"tools": [{"title": "t", "module": "pkg.tools", "modul": "pkg.tools.typo"}]})

    _assert_value_free(exc, "pkg.tools.typo")
    assert store.persisted == []


async def test_apply_replace_stops_an_extension_refusal_at_the_extensions_map(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, _admin, _bus = _service(store)
    document = {"mcp": [{"title": "srv", "config": {"url": "http://x"}, "extensions": {"echo": [[12345]]}}]}

    with pytest.raises(ManifestSchemaError, match=r"^mcp\.0\.extensions: ") as exc:
        await service.apply_replace(document)

    _assert_value_free(exc, "12345")
    assert "echo" not in str(exc.value).split(": ", 1)[0]
    assert store.persisted == []


async def test_apply_change_mutator_rerun_is_tolerated(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    # The store re-runs the mutator (a simulated concurrency conflict) before it
    # persists; a pure mutator yields the same document and persists once.
    store = RetryingConfigStore(manifest={"mcp": []})
    service, admin, _bus = _service(store)

    def add_server(document: dict[str, Any]) -> None:
        document["mcp"] = [*document.get("mcp", []), {"title": "srv", "config": {"url": "http://x"}}]

    result = await service.apply_change(add_server)

    assert store.persisted == [{"mcp": [{"title": "srv", "config": {"url": "http://x"}}]}]
    assert result.document == {"mcp": [{"title": "srv", "config": {"url": "http://x"}}]}
    assert admin.calls == 1


# ---------------------------------------------------------------------------
# apply_replace
# ---------------------------------------------------------------------------


async def test_apply_replace_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": [{"title": "old", "config": {"url": "http://old"}}]})
    service, admin, bus = _service(store)

    document = {"mcp": [{"title": "new", "config": {"url": "http://new"}}]}
    result = await service.apply_replace(document)

    assert store.manifest == document
    assert admin.calls == 1
    assert bus.publish_calls[0][0] == {"op": "reload_config"}
    assert bus.publish_calls[0][1] is None
    assert result.document == document


async def test_apply_replace_names_an_unknown_top_level_key(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, _admin, _bus = _service(store)

    with pytest.raises(ManifestSchemaError, match=r"^unknown field connectorz$"):
        await service.apply_replace({"connectorz": []})

    assert store.persisted == []


_BROKEN_SECTIONS: list[Any] = [
    [{"title": "srv", "config": {"adress": "http://x"}}],
    [{"config": {"url": "http://x"}}, "srv"],
    {"srv": {"url": "http://x"}},
]


@pytest.mark.parametrize("broken", _BROKEN_SECTIONS)
async def test_a_valid_document_replaces_a_broken_stored_one(monkeypatch: pytest.MonkeyPatch, broken: Any) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": broken})
    service, admin, _bus = _service(store)
    document = {"mcp": [{"title": "srv", "config": {"url": "http://x"}}]}

    await service.apply_replace(copy.deepcopy(document))

    assert store.manifest == document
    assert admin.calls == 1


async def test_replacing_a_broken_stored_document_names_the_posted_ones_faults_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": [{"title": "srv", "config": {"adress": "http://x"}}]})
    service, _admin, _bus = _service(store)

    with pytest.raises(ManifestSchemaError, match=r"^unknown field connectorz$"):
        await service.apply_replace({"mcp": [{"title": "srv", "config": {"url": "http://x"}}], "connectorz": []})


async def test_a_mutation_repairs_a_broken_stored_section(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": [{"title": "srv", "config": {"adress": "http://x"}}]})
    service, _admin, _bus = _service(store)
    repaired = [{"title": "srv", "config": {"url": "http://x"}}]

    await service.apply_change(lambda document: document.update(mcp=copy.deepcopy(repaired)))

    assert store.manifest == {"mcp": repaired}


# ---------------------------------------------------------------------------
# Titles — names of the one list of tools' and connectors' names
# ---------------------------------------------------------------------------


def _titled(*titles: str) -> dict[str, Any]:
    return {"mcp": [{"title": title, "config": {"url": "http://x"}} for title in titles]}


async def _write_titles(service: Any, door: str, *titles: str) -> None:
    document = _titled(*titles)
    if door == "replace":
        await service.apply_replace(document)
    elif door == "change":
        await service.apply_change(lambda stored: stored.update(document))
    else:

        async def prepare(_stored: dict[str, str]) -> tuple[dict[str, str], Any]:
            return {"SOME_KEY": "v"}, lambda stored: stored.update(document)

        await service.apply_env_and_change(prepare)


@pytest.mark.parametrize("door", ["replace", "change", "env"])
async def test_an_added_title_another_holds_is_refused_as_it_is_served(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest=_titled("srv"))
    service, admin, _bus = _service(
        store, live_surface_checks=FakeLiveSurfaceChecks(holders={"my_search": "preset my_search"})
    )

    with pytest.raises(ConflictError) as caught:
        await _write_titles(service, door, "srv", "My-Search")

    assert str(caught.value) == "my_search is taken by preset my_search"
    assert store.persisted == []
    assert store.env_writes == []
    assert admin.calls == 0


@pytest.mark.parametrize("door", ["replace", "change", "env"])
async def test_a_title_the_document_holds_twice_is_refused(monkeypatch: pytest.MonkeyPatch, door: str) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest=_titled("srv"))
    service, _admin, _bus = _service(store)

    with pytest.raises(ConflictError) as caught:
        await _write_titles(service, door, "My-Search", "my_search")

    assert str(caught.value) == "my_search is taken by the manifest entry My-Search"
    assert store.persisted == []
    assert store.env_writes == []


@pytest.mark.parametrize(("title", "served"), [("acme-", "acme_"), ("a--b", "a__b"), ("a-_b", "a__b")])
@pytest.mark.parametrize("door", ["replace", "change", "env"])
async def test_a_title_that_breaks_the_split_of_a_served_name_is_refused(
    monkeypatch: pytest.MonkeyPatch, door: str, title: str, served: str
) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest=_titled("srv"))
    service, _admin, _bus = _service(store)

    with pytest.raises(ValueError, match=f"^manifest entry {title} is served as {served}: ") as caught:
        await _write_titles(service, door, title)

    assert str(caught.value).endswith(f"manifest entry name {served} must not hold __ or end in _")
    assert store.persisted == []
    assert store.env_writes == []


@pytest.mark.parametrize("door", ["replace", "change", "env"])
async def test_a_title_the_stored_document_holds_is_not_asked(monkeypatch: pytest.MonkeyPatch, door: str) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest=_titled("srv"))
    service, _admin, _bus = _service(store, live_surface_checks=FakeLiveSurfaceChecks(holders={"srv": "the platform"}))

    await _write_titles(service, door, "srv", "other")

    assert [entry["title"] for entry in store.manifest["mcp"]] == ["srv", "other"]


@pytest.mark.parametrize(("sub_service", "refused"), [("mail", False), (None, True)])
async def test_a_connector_holds_its_name_against_every_entry_but_its_own_server_s(
    monkeypatch: pytest.MonkeyPatch, sub_service: str | None, refused: bool
) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, _admin, _bus = _service(
        store, live_surface_checks=FakeLiveSurfaceChecks(holders={"acme": "connector acme"})
    )
    document = _titled("acme")
    document["mcp"][0]["managed"] = {"connector_id": "acme", "sub_service": sub_service}

    if refused:
        with pytest.raises(ConflictError, match=r"^acme is taken by connector acme$"):
            await service.apply_replace(document)
    else:
        await service.apply_replace(document)

    assert len(store.persisted) == (0 if refused else 1)


async def test_apply_replace_validates_before_persist(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, admin, bus = _service(store)

    with pytest.raises(ManifestSchemaError):
        await service.apply_replace({"tools": "not-a-list"})

    # A replace has no mutator to abort, so validation must precede the persist.
    assert store.persisted == []
    assert store.manifest == {"mcp": []}
    assert admin.calls == 0
    assert bus.publish_calls == []


# ---------------------------------------------------------------------------
# Secret seal — a resolved !ENV secret never bakes to disk
# ---------------------------------------------------------------------------

# A manifest's mcp section is only ever read through the RESOLVED view, so the natural
# round-trip (read the resolved view → edit → post it back) hands the pipeline resolved
# secret values. The seal retags them back to the operator's !ENV marker before persist,
# and refuses a stranded resolved secret with no marker origin.
_TOKEN = "super-secret-token-value"


def _resolved(document: dict[str, Any]) -> dict[str, Any]:
    """The RESOLVED view a client reads through ``GET /api/manifest`` — ``!ENV``
    markers materialized against the current env, exactly as the live manifest
    exposes them."""
    return parse_manifest_expanded(dump_manifest(cast("Any", document)))


def _marker_manifest() -> dict[str, Any]:
    """A manifest whose one mcp server carries an ``!ENV`` auth header marker."""
    return {
        "mcp": [
            {"title": "srv", "config": {"url": "http://x", "headers": {"Authorization": "!ENV ${TOKEN}"}}},
        ]
    }


async def test_apply_change_resolved_round_trip_restores_env_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    # The exact set_mcp_config round-trip: the client reads the RESOLVED mcp section,
    # edits it, and posts it back as document["mcp"] = <resolved list>. The seal must
    # restore the operator's !ENV marker so no resolved token bakes to disk.
    enable_bus(monkeypatch)
    monkeypatch.setenv("TOKEN", _TOKEN)
    store = FakeConfigStore(manifest=_marker_manifest())
    service, _admin, _bus = _service(store)
    resolved = _resolved(store.manifest)
    # The client read the resolved view: its Authorization is the plaintext token.
    assert resolved["mcp"][0]["config"]["headers"]["Authorization"] == _TOKEN

    def post_resolved(document: dict[str, Any]) -> None:
        # set_mcp_config's mutator: wholesale-replace mcp with the client-supplied
        # (resolved) list.
        document["mcp"] = copy.deepcopy(resolved["mcp"])

    result = await service.apply_change(post_resolved)

    # The persisted document restored the !ENV marker; the resolved token never landed.
    assert result.document is not None
    assert result.document["mcp"][0]["config"]["headers"]["Authorization"] == "!ENV ${TOKEN}"
    assert _TOKEN not in str(store.persisted)


async def test_apply_replace_resolved_round_trip_restores_env_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    # A whole-document replace carrying a resolved secret where the current doc has a
    # marker is retagged, so the marker persists.
    enable_bus(monkeypatch)
    monkeypatch.setenv("TOKEN", _TOKEN)
    store = FakeConfigStore(manifest=_marker_manifest())
    service, _admin, _bus = _service(store)

    replacement = copy.deepcopy(_resolved(store.manifest))
    result = await service.apply_replace(replacement)

    assert result.document is not None
    assert result.document["mcp"][0]["config"]["headers"]["Authorization"] == "!ENV ${TOKEN}"
    assert _TOKEN not in str(store.persisted)


def _behind_the_store(monkeypatch: pytest.MonkeyPatch) -> FakeConfigStore:
    """A store whose secret was changed while this process still runs on the value before."""
    enable_bus(monkeypatch)
    monkeypatch.setenv("TOK", "token-before-the-change")
    return FakeConfigStore(
        manifest={"mcp": [{"title": "srv", "config": {"command": "serve", "env": {"TOKEN": "!ENV ${TOK}"}}}]},
        env={"TOK": _TOKEN},
    )


async def test_a_worker_behind_on_a_changed_secret_puts_the_marker_back_for_its_new_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _behind_the_store(monkeypatch)
    stored = copy.deepcopy(store.manifest)
    service, _admin, _bus = _service(store)

    await service.apply_replace({"mcp": [{"title": "srv", "config": {"command": "serve", "env": {"TOKEN": _TOKEN}}}]})

    assert store.manifest == stored


async def test_a_worker_behind_on_a_changed_secret_never_writes_its_new_value(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _behind_the_store(monkeypatch)
    service, _admin, _bus = _service(store)

    def leak(document: dict[str, Any]) -> None:
        document["mcp"][0]["config"]["env"]["COPY"] = _TOKEN

    with pytest.raises(ResolvedSecretError, match="TOK") as caught:
        await service.apply_change(leak)

    assert _TOKEN not in str(caught.value)
    assert store.persisted == []


@pytest.mark.parametrize("door", ["apply_change", "apply_replace"])
async def test_a_manifest_is_judged_by_the_stored_settings_and_not_the_worker_s(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    disable_bus(monkeypatch)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_HOOKS_REDIS_URL", raising=False)
    store = FakeConfigStore(manifest={}, env={"TAI_DEFAULT_REDIS_URL": "redis://localhost:6379/0"})
    service, _admin, _bus = _service(store)

    if door == "apply_change":
        await service.apply_change(lambda document: document.update(backend_module="myapp.backend"))
    else:
        await service.apply_replace({"backend_module": "myapp.backend"})

    assert store.manifest == {"backend_module": "myapp.backend"}


async def test_apply_replace_stranded_resolved_secret_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # A replacement carrying a resolved secret whose entry has NO marker origin (its
    # identity was renamed away) is a stranded plaintext secret — refused loudly.
    enable_bus(monkeypatch)
    monkeypatch.setenv("TOKEN", _TOKEN)
    store = FakeConfigStore(manifest=_marker_manifest())
    service, admin, bus = _service(store)

    stranded = copy.deepcopy(_resolved(store.manifest))
    stranded["mcp"][0]["title"] = "renamed"  # no marker origin now; the token is plaintext

    with pytest.raises(ResolvedSecretError) as exc:
        await service.apply_replace(stranded)

    # ValueError-mappable to a 400 by the operations layer, and it names the offending path.
    assert isinstance(exc.value, ValueError)
    assert str(exc.value) == (
        "mcp[0].config.headers.Authorization would store in plain text the value of TOKEN; "
        "write the variable there as an !ENV marker"
    )
    # Refused before any persist.
    assert store.persisted == []
    assert admin.calls == 0
    assert bus.publish_calls == []


async def test_apply_change_pure_marker_mutator_persists_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    # A pure in-place mutator whose leaves already carry !ENV markers (a connector-style
    # append of a preserved-marker entry) is a retag no-op and passes the leak net with
    # no false rejection — the markers persist verbatim.
    enable_bus(monkeypatch)
    monkeypatch.setenv("TOKEN", _TOKEN)
    monkeypatch.setenv("OTHER", "other-secret-value")
    store = FakeConfigStore(manifest={"mcp": [{"title": "srv", "config": {"env": {"KEY": "!ENV ${TOKEN}"}}}]})
    service, _admin, _bus = _service(store)

    def append_marker_entry(document: dict[str, Any]) -> None:
        document["mcp"].append({"title": "srv2", "config": {"env": {"KEY2": "!ENV ${OTHER}"}}})

    result = await service.apply_change(append_marker_entry)

    assert result.document is not None
    # Both the untouched and the appended entries keep their !ENV markers verbatim.
    assert result.document["mcp"][0]["config"]["env"]["KEY"] == "!ENV ${TOKEN}"
    assert result.document["mcp"][1]["config"]["env"]["KEY2"] == "!ENV ${OTHER}"
    assert _TOKEN not in str(store.persisted)


# ---------------------------------------------------------------------------
# Extension combos — every combo of the candidate is dry-run bound before the write
# ---------------------------------------------------------------------------

_CHECK_DOCUMENT: dict[str, Any] = {
    "tools": [{"title": "a", "module": "tests.app._fixtures.tools_check", "include": ["echo"]}],
    "mcp": [{"title": "m", "config": {"url": "http://x"}}],
}


def _attach(section: str, entry: int | None, tool: str, combos: list[list[Any]]) -> Any:
    """A mutator attaching ``combos`` to ``tool`` on ``section`` (entry ``entry``, or the ``api_tools`` block)."""

    def mutator(document: dict[str, Any]) -> None:
        if entry is None:
            document.setdefault(section, {})["extensions"] = {tool: combos}
        else:
            document[section][entry]["extensions"] = {tool: combos}

    return mutator


@pytest.mark.parametrize(
    ("section", "entry", "tool", "combos", "path"),
    [
        ("tools", 0, "echo", [[{"name": "labelled", "config": {"label": "x"}}]], "tools[a].extensions[echo][0]"),
        ("mcp", 0, "fetch", [[{"name": "labelled", "config": {"label": "x"}}]], "mcp[m].extensions[fetch][0]"),
        (
            "api_tools",
            None,
            "op",
            [["cache"], [{"name": "labelled", "config": {"label": "x"}}]],
            "api_tools.extensions[op][1]",
        ),
    ],
)
async def test_apply_change_refuses_a_combo_the_check_refuses(
    monkeypatch: pytest.MonkeyPatch, section: str, entry: int | None, tool: str, combos: list[list[Any]], path: str
) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest=copy.deepcopy(_CHECK_DOCUMENT))
    service, admin, bus = _service(store, live_surface_checks=FakeLiveSurfaceChecks(refuse="x"))

    with pytest.raises(ValueError, match="cannot bind: refused") as caught:
        await service.apply_change(_attach(section, entry, tool, combos))

    assert str(caught.value) == f"{path}: extension 'labelled' on tool '{tool}' cannot bind: refused"
    assert isinstance(caught.value.__cause__, ExtensionComboRefusedError)
    assert store.manifest == _CHECK_DOCUMENT
    assert store.persisted == []
    assert admin.calls == 0
    assert bus.publish_calls == []


async def test_apply_replace_refuses_a_combo_the_check_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store = FakeConfigStore(manifest=copy.deepcopy(_CHECK_DOCUMENT))
    service, admin, bus = _service(store, live_surface_checks=FakeLiveSurfaceChecks(refuse="x"))
    document = copy.deepcopy(_CHECK_DOCUMENT)
    _attach("tools", 0, "echo", [[{"name": "labelled", "config": {"label": "x"}}]])(document)

    with pytest.raises(ValueError, match=r"^tools\[a\]\.extensions\[echo\]\[0\]: extension 'labelled' on tool"):
        await service.apply_replace(document)

    assert store.manifest == _CHECK_DOCUMENT
    assert store.persisted == []
    assert admin.calls == 0
    assert bus.publish_calls == []


@pytest.mark.parametrize("door", ["apply_change", "apply_replace"])
async def test_a_manifest_write_resolves_a_marker_on_a_key_the_deployment_sets_to_the_deployment_s_value(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    # The store still holds a copy of a key the deployment sets; a reload keeps the deployment's
    # value, so the new marker resolves to it and the combo binds as every worker will bind it.
    enable_bus(monkeypatch)
    monkeypatch.setenv("EXT_L", "ok")
    recapture_deployment_env()
    store = FakeConfigStore(manifest=copy.deepcopy(_CHECK_DOCUMENT), env={"EXT_L": "x"})
    checks = FakeLiveSurfaceChecks(refuse="x")
    service, admin, _bus = _service(store, live_surface_checks=checks)
    attach = _attach("tools", 0, "echo", [[{"name": "labelled", "config": {"label": "!ENV ${EXT_L}"}}]])

    if door == "apply_change":
        await service.apply_change(attach)
    else:
        document = copy.deepcopy(_CHECK_DOCUMENT)
        attach(document)
        await service.apply_replace(document)

    assert checks.calls == [("echo", [{"name": "labelled", "config": {"label": "ok"}}], None)]
    assert store.manifest["tools"][0]["extensions"] == {
        "echo": [[{"name": "labelled", "config": {"label": "!ENV ${EXT_L}"}}]]
    }
    assert admin.calls == 1


class _ConcurrentWriteStore(FakeConfigStore):
    """A store another writer changes between the service's read and its transaction."""

    def __init__(self, *, manifest: dict[str, Any], concurrent: Any) -> None:
        super().__init__(manifest=manifest)
        self._concurrent = concurrent

    def mutate_manifest(self, mutator: Any) -> dict[str, Any]:
        self._concurrent(self.manifest)
        return super().mutate_manifest(mutator)


async def test_apply_change_validates_the_document_a_concurrent_write_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    # The change is valid against the manifest it was built on; the transaction runs it on a
    # manifest another writer changed meanwhile, and that result is validated and refused.
    enable_bus(monkeypatch)
    refused = _attach("mcp", 0, "fetch", [[{"name": "labelled", "config": {"label": "x"}}]])
    store = _ConcurrentWriteStore(manifest=copy.deepcopy(_CHECK_DOCUMENT), concurrent=refused)
    service, admin, bus = _service(store, live_surface_checks=FakeLiveSurfaceChecks(refuse="x"))

    with pytest.raises(ValueError, match=r"^mcp\[m\]\.extensions\[fetch\]\[0\]: extension 'labelled' on tool"):
        await service.apply_change(_attach("tools", 0, "echo", [["cache"]]))

    assert store.persisted == []
    assert admin.calls == 0
    assert bus.publish_calls == []


class _ListingAdmin(FakeReloadAdmin):
    """A reload admin whose server listing first runs ``during``, as a change landing mid-listing does."""

    def __init__(self, during: Any) -> None:
        super().__init__(served={"m": ["m__a", "m__b"]})
        self._during = during

    async def served_mcp_names(self, config: Any) -> list[str]:
        self._during()
        return await super().served_mcp_names(config)


def _pick(include: list[str], then: Any = None) -> Any:
    """A mutator that narrows the ``m`` server to ``include`` (so its server is listed), then runs ``then``."""

    def mutator(document: dict[str, Any]) -> None:
        document["mcp"][0]["include"] = include
        if then is not None:
            then(document)

    return mutator


async def _write(service: Any, store: FakeConfigStore, door: str, mutator: Any) -> None:
    """Drive ``mutator`` through ``apply_change``, or as the whole document through ``apply_replace``."""
    if door == "change":
        await service.apply_change(mutator)
        return
    document = copy.deepcopy(store.manifest)
    mutator(document)
    await service.apply_replace(document)


_DOORS = ["change", "replace"]


@pytest.mark.parametrize("door", _DOORS)
async def test_an_env_change_during_the_listing_refuses_the_marker_it_leaves_dangling(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    enable_bus(monkeypatch)
    monkeypatch.setenv("PICK_RACE", "m__b")
    admin = _ListingAdmin(lambda: monkeypatch.delenv("PICK_RACE"))
    store = FakeConfigStore(manifest=copy.deepcopy(_CHECK_DOCUMENT))
    service, _admin, bus = _service(store, admin=admin)

    with pytest.raises(ValueError, match=r"markers dangling .*PICK_RACE"):
        await _write(service, store, door, _pick(["m__a", "!ENV ${PICK_RACE}"]))

    assert admin.listed == ["m"]
    assert store.persisted == []
    assert store.manifest == _CHECK_DOCUMENT
    assert bus.publish_calls == []


@pytest.mark.parametrize("door", _DOORS)
async def test_a_bus_removed_during_the_listing_refuses_the_backend_it_leaves(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    # The hooks store is shared, so the bus removed mid-listing is the only invariant the backend breaks.
    monkeypatch.setenv("HOOKS_REDIS_URL", "redis://localhost:6379/0")
    # No referee holds the unpicked names, so the held-unpick check reads no live hooks store.
    monkeypatch.setattr(type(instance.app.tools), "rename_referees", lambda _self: [])
    enable_bus(monkeypatch)
    admin = _ListingAdmin(lambda: disable_bus(monkeypatch))
    store = FakeConfigStore(manifest=copy.deepcopy(_CHECK_DOCUMENT))
    service, _admin, bus = _service(store, admin=admin)

    def add_backend(document: dict[str, Any]) -> None:
        document["backend_module"] = "myapp.backend"

    with pytest.raises(BackendNeedsBusError):
        await _write(service, store, door, _pick(["m__a"], then=add_backend))

    assert admin.listed == ["m"]
    assert store.persisted == []
    assert bus.publish_calls == []


@pytest.mark.parametrize("door", _DOORS)
async def test_a_serving_generation_swapped_during_the_listing_rechecks_the_combos(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    # The combo check dry-runs against the live generation's registry; one installed during
    # the listing refuses the combo the outgoing one accepted.
    enable_bus(monkeypatch)
    swapped = epoch_module.Epoch(number=0, core=instance.app._build_serving_core())
    admin = _ListingAdmin(lambda: monkeypatch.setattr(epoch_module, "_current", swapped))
    store = FakeConfigStore(manifest=copy.deepcopy(_CHECK_DOCUMENT))
    checks: list[bool] = []

    class _SwapRefusingChecks(FakeLiveSurfaceChecks):
        def check_combo(self, tool: str, combo: Any, *, base: Any) -> None:
            checks.append(epoch_module.current_epoch_or_none() is swapped)
            if checks[-1]:
                raise ExtensionComboRefusedError(f"extension 'labelled' on tool '{tool}' cannot bind: refused")

    service, _admin, bus = _service(store, admin=admin, live_surface_checks=_SwapRefusingChecks())
    attach = _attach("tools", 0, "echo", [[{"name": "labelled", "config": {"label": "y"}}]])

    with pytest.raises(ValueError, match=r"^tools\[a\]\.extensions\[echo\]\[0\]: .* cannot bind: refused$"):
        await _write(service, store, door, _pick(["m__a"], then=attach))

    assert checks == [False, True]
    assert store.persisted == []
    assert bus.publish_calls == []


async def test_the_check_receives_every_combo_once_with_settings_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    monkeypatch.setenv("EXT_LABEL", "resolved-label")
    store = FakeConfigStore(manifest=copy.deepcopy(_CHECK_DOCUMENT))
    checks = FakeLiveSurfaceChecks(faces=frozenset({"op"}))
    service, _admin, _bus = _service(store, live_surface_checks=checks)
    marked = {"name": "labelled", "config": {"label": "!ENV ${EXT_LABEL}"}}

    def attach_everywhere(document: dict[str, Any]) -> None:
        document["tools"][0]["extensions"] = {"echo": [[marked], ["cache"]]}
        document["mcp"][0]["extensions"] = {"m__fetch": [["cache", marked]]}
        document["api_tools"] = {"extensions": {"op": [[marked]]}}

    await service.apply_change(attach_everywhere)

    resolved = {"name": "labelled", "config": {"label": "resolved-label"}}
    assert checks.calls == [
        ("echo", [resolved], None),
        ("echo", ["cache"], None),
        ("m__fetch", ["cache", resolved], None),
        ("op", [resolved], None),
    ]
    assert store.manifest["tools"][0]["extensions"]["echo"][0][0]["config"]["label"] == "!ENV ${EXT_LABEL}"


@pytest.mark.parametrize("door", _DOORS)
async def test_each_check_receives_the_base_served_under_the_combos_tool_name(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    # ``echo`` is served, ``m__fetch`` is not: its combo is checked with no base.
    enable_bus(monkeypatch)
    served = object()
    store = FakeConfigStore(manifest=copy.deepcopy(_CHECK_DOCUMENT))
    checks = FakeLiveSurfaceChecks(served={"echo": served})
    service, _admin, _bus = _service(store, live_surface_checks=checks)
    labelled = {"name": "labelled", "config": {"label": "y"}}

    def attach(document: dict[str, Any]) -> None:
        document["tools"][0]["extensions"] = {"echo": [[labelled]]}
        document["mcp"][0]["extensions"] = {"m__fetch": [["cache"]]}

    await _write(service, store, door, attach)

    assert checks.calls == [("echo", [labelled], served), ("m__fetch", ["cache"], None)]


@pytest.mark.parametrize("door", _DOORS)
async def test_a_tool_surface_change_during_the_listing_retakes_the_bases_and_validates_against_them(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    enable_bus(monkeypatch)
    before, after = object(), object()
    checks = FakeLiveSurfaceChecks(served={"echo": before})

    def rebind() -> None:
        bump_tool_surface_generation()
        checks.served = {"echo": after}

    admin = _ListingAdmin(rebind)
    store = FakeConfigStore(manifest=copy.deepcopy(_CHECK_DOCUMENT))
    service, _admin, _bus = _service(store, admin=admin, live_surface_checks=checks)
    labelled = {"name": "labelled", "config": {"label": "y"}}
    attach = _attach("tools", 0, "echo", [[labelled]])

    await _write(service, store, door, _pick(["m__a"], then=attach))

    assert checks.calls == [("echo", [labelled], before), ("echo", [labelled], after)]
    assert store.manifest["tools"][0]["extensions"] == {"echo": [[labelled]]}


async def test_a_dangling_marker_in_a_setting_is_refused_before_the_check_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    monkeypatch.delenv("EXT_UNSET", raising=False)
    store = FakeConfigStore(manifest=copy.deepcopy(_CHECK_DOCUMENT))
    checks = FakeLiveSurfaceChecks()
    service, _admin, _bus = _service(store, live_surface_checks=checks)

    with pytest.raises(ValueError, match="leaves manifest !ENV markers dangling") as caught:
        await service.apply_change(
            _attach("tools", 0, "echo", [[{"name": "labelled_n", "config": {"n": "!ENV ${EXT_UNSET}"}}]])
        )

    assert str(caught.value) == (
        "Refusing a change that leaves manifest !ENV markers dangling — these references resolve to no env var "
        'and would silently run on "N/A": EXT_UNSET (at /tools/0/extensions/echo/0/0/config/n).'
    )
    assert checks.calls == []
    assert store.manifest == _CHECK_DOCUMENT


_LABELLED_N_TYPE = (
    "tools[a].extensions[echo][0]: extension 'labelled_n' on tool 'echo' cannot bind: extension 'labelled_n' "
    "config: value does not match schema at $.n: breaks the schema's 'type' rule: 'integer' (the value is not shown)"
)


@pytest.mark.usefixtures(clean_server.__name__)
async def test_the_live_check_refuses_settings_breaking_a_declared_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    secret = "s3cr3t-env-value"
    monkeypatch.setenv("EXT_SECRET", secret)
    monkeypatch.setenv("EXT_LABEL", "hello")
    async with booted_check_app():
        store = FakeConfigStore(manifest=copy.deepcopy(_CHECK_DOCUMENT))
        service, admin, _bus = _service(store, live_surface_checks=ServingSideChecks(instance.app))
        factory_calls().clear()

        with pytest.raises(ValueError, match="'required' rule") as missing:
            await service.apply_change(_attach("tools", 0, "echo", [[{"name": "labelled", "config": {}}]]))
        assert str(missing.value) == (
            "tools[a].extensions[echo][0]: extension 'labelled' on tool 'echo' cannot bind: extension 'labelled' "
            "config: value does not match schema at $: breaks the schema's 'required' rule: 'label' "
            "(the value is not shown)"
        )

        with pytest.raises(ValueError, match="'type' rule") as typed:
            await service.apply_change(
                _attach("tools", 0, "echo", [[{"name": "labelled_n", "config": {"n": "!ENV ${EXT_SECRET}"}}]])
            )
        assert str(typed.value) == _LABELLED_N_TYPE
        links = exception_chain(typed.value)
        for link in links:
            assert secret not in str(link)
            assert secret not in repr(link.args)
            assert not isinstance(link, (JsonSchemaValidationError, jsonschema.ValidationError))
        refused = [link for link in links if isinstance(link, ExtensionComboRefusedError)]
        assert len(refused) == 1
        assert refused[0].__cause__ is None
        assert refused[0].__context__ is None
        assert store.manifest == _CHECK_DOCUMENT
        assert admin.calls == 0

        await service.apply_change(
            _attach("tools", 0, "echo", [[{"name": "labelled", "config": {"label": "!ENV ${EXT_LABEL}"}}]])
        )
        assert store.manifest["tools"][0]["extensions"] == {
            "echo": [[{"name": "labelled", "config": {"label": "!ENV ${EXT_LABEL}"}}]]
        }
        assert factory_calls() == ["labelled"]

        factory_calls().clear()
        await service.apply_change(_attach("tools", 0, "echo", [[{"name": "not_loaded", "config": {"anything": 1}}]]))
        assert store.manifest["tools"][0]["extensions"] == {
            "echo": [[{"name": "not_loaded", "config": {"anything": 1}}]]
        }
        assert factory_calls() == []
