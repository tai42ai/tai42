"""Preset rehydrate durability and quarantine: rehydrate re-registers only
store-backed presets, skips a record whose active body is absent, quarantines the
three stale-preset causes, self-registers idempotently, stores and resets a
quarantine reason, and quarantines on a reconcile re-register failure."""

from __future__ import annotations

import asyncio
import logging

import pytest
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_contract.presets import PresetBody, PresetOwnership, PresetSeed, PresetSpec
from tai42_contract.presets.errors import PresetNotFoundError

from tai42_skeleton.app.instance import app
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.presets.store import PresetStoreView

from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.preset_ownership import DEPLOYMENT_PRESET, DEPLOYMENT_PRESET_FIELDS, store_preset_body
from ._manager_fixtures import FakeVersioningPg, _create_versioned, _live_tool_names, _manifest

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform")


def test_rehydrate_reregisters_only_store_backed_presets(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            # A registration with no store row (bound directly, never persisted)
            # alongside a persisted one.
            await mgr.register("unbacked", "weather", {"units": "e"}, [], "d")
            await _create_versioned("ver", "weather", {"units": "v"}, [])

            # Simulate reload_config wiping every runtime preset, then rehydrate.
            for name in ("unbacked", "ver"):
                await mgr.remove(name)
            await mgr.rehydrate()

            tools = set(await app.tools.get_tools())
            assert "ver" in tools
            assert "unbacked" not in tools
            assert set(mgr.registered_names()) == {"ver"}  # only the store-backed one rebuilt
            assert await app.tools.run_tool("ver", {"city": "x"}) == {"city": "x", "units": "v"}

    asyncio.run(run())


def test_rehydrate_quarantines_foreign_name(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            # Seed a persisted preset whose NAME is a live base tool. The store's
            # create-time collision guard (rightly) blocks this via the preset
            # view, so seed through the generic store to model a name that only
            # BECAME a base tool after the preset was persisted.
            body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
            await app.versioning.store.create(
                "preset", "weather", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            await mgr.rehydrate()  # app still boots — no raise

            assert mgr.is_quarantined("weather")
            # Not registered as a preset; the foreign base tool still owns the name.
            assert not mgr.is_registered("weather")
            assert await app.tools.run_tool("weather", {"city": "x"}) == {"city": "x", "units": "metric"}

            # The DELETE-conflicted branch drops the quarantine entry immediately.
            mgr.drop_quarantine("weather")
            assert not mgr.is_quarantined("weather")

    asyncio.run(run())


def test_rehydrate_quarantines_missing_base_tool(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            await app.presets.store.create_preset(
                PresetSpec(name="orphan", description="d", base_tool="gone_tool", fixed_kwargs={}),
                extensions=[],
                ownership=DEPLOYMENT_PRESET,
            )
            await mgr.rehydrate()
            assert mgr.is_quarantined("orphan")
            assert not mgr.is_registered("orphan")
            assert "orphan" not in await app.tools.get_tools()

    asyncio.run(run())


def test_rehydrate_quarantines_preset_owned_base(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            # A valid versioned preset, plus another whose base_tool is that preset
            # — a preset may not be another preset's base, in EITHER load order.
            await _create_versioned("base_preset", "weather", {"units": "v"}, [])
            await app.presets.store.create_preset(
                PresetSpec(name="chained", description="d", base_tool="base_preset", fixed_kwargs={}),
                extensions=[],
                ownership=DEPLOYMENT_PRESET,
            )
            await mgr.remove("base_preset")  # clear runtime state before the rehydrate
            await mgr.rehydrate()

            assert mgr.is_registered("base_preset")  # the legitimate one rebuilt
            assert mgr.is_quarantined("chained")  # the preset-on-preset rejected
            assert not mgr.is_registered("chained")

    asyncio.run(run())


def test_rehydrate_quarantines_a_base_derived_from_a_preset_in_every_load_order(versioning_pg: FakeVersioningPg):
    expected = "its base tool 'mid_exta' is derived from preset 'mid'"

    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            # ``mid`` binds the ``mid_exta`` branch; two stored presets sit on that branch, one
            # loading before ``mid`` and one after it.
            await _create_versioned("mid", "weather", {"units": "v"}, [["exta"]])
            for name in ("aa_chained", "zz_chained"):
                await app.presets.store.create_preset(
                    PresetSpec(name=name, description="d", base_tool="mid_exta", fixed_kwargs={}),
                    extensions=[],
                    ownership=DEPLOYMENT_PRESET,
                )

            # A reload rehydrate, with ``mid`` and its branch still bound.
            await mgr.rehydrate()
            assert mgr.is_registered("mid")
            assert {n: mgr.quarantine_reason(n) for n in ("aa_chained", "zz_chained")} == {
                "aa_chained": expected,
                "zz_chained": expected,
            }

            # A cold rehydrate, with nothing bound beforehand.
            await mgr.remove("mid")
            await mgr.rehydrate()
            assert mgr.is_registered("mid")
            assert {n: mgr.quarantine_reason(n) for n in ("aa_chained", "zz_chained")} == {
                "aa_chained": expected,
                "zz_chained": expected,
            }

    asyncio.run(run())


def test_rehydrate_idempotent_self_registration_no_conflict(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            await _create_versioned("wv", "weather", {"units": "v"}, [["exta"]])
            # A second rehydrate (as a redundant reload would trigger) rebuilds the
            # same preset cleanly — no conflict, still runnable, exactly one branch.
            await mgr.rehydrate()
            assert mgr.is_registered("wv")
            assert not mgr.is_quarantined("wv")
            assert await app.tools.run_tool("wv", {"city": "x"}) == {"city": "x", "units": "v"}
            assert _live_tool_names().count("wv_exta") == 1

    asyncio.run(run())


def test_stored_presets_read_as_changed_once_another_worker_writes_one(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            assert await mgr.stored_presets_changed() is False
            for name, base in (("ver", "weather"), ("no_base", "absent_tool")):
                await app.presets.store.create_preset(
                    PresetSpec(name=name, description="d", base_tool=base, fixed_kwargs={}),
                    extensions=[],
                    ownership=DEPLOYMENT_PRESET,
                )
            assert await mgr.stored_presets_changed() is True

            # A conflicted record is one this worker has read, as a bound one is.
            await mgr.rehydrate()
            assert mgr.is_quarantined("no_base")
            assert await mgr.stored_presets_changed() is False

            await app.versioning.store.delete("preset", "ver")
            assert await mgr.stored_presets_changed() is True

    asyncio.run(run())


def test_quarantine_reason_readable_and_cleared(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            # A stored preset whose name is a live base tool quarantines on rehydrate.
            body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
            await app.versioning.store.create(
                "preset", "weather", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            await mgr.rehydrate()

            assert mgr.is_quarantined("weather")
            reason = mgr.quarantine_reason("weather")
            assert reason == "its name 'weather' is taken"
            assert mgr.displaced_from("weather") == "weather"
            # A non-quarantined / unknown name carries no reason.
            assert mgr.quarantine_reason("nope") is None
            assert mgr.displaced_from("nope") is None
            # Drop clears BOTH membership and the reason.
            mgr.drop_quarantine("weather")
            assert not mgr.is_quarantined("weather")
            assert mgr.quarantine_reason("weather") is None

    asyncio.run(run())


def test_quarantine_reason_bulk_reset_is_coherent(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            await app.presets.store.create_preset(
                PresetSpec(name="orphan", description="d", base_tool="gone_tool", fixed_kwargs={}),
                extensions=[],
                ownership=DEPLOYMENT_PRESET,
            )
            await mgr.rehydrate()
            assert "gone_tool" in (mgr.quarantine_reason("orphan") or "")

            # A second rehydrate wipes the map wholesale then rebuilds it — still
            # quarantined, same reason, no stale entry accreted.
            await mgr.rehydrate()
            assert mgr.is_quarantined("orphan")
            assert "gone_tool" in (mgr.quarantine_reason("orphan") or "")
            assert set(mgr.quarantined_names()) == {"orphan"}

    asyncio.run(run())


def test_reconcile_quarantines_on_reregister_failure(versioning_pg: FakeVersioningPg, monkeypatch):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            await _create_versioned("wv", "weather", {"units": "v"}, [])

            # The base tool is still live, but re-registration fails (the environment
            # changed after the reload) — the preset is quarantined, never left
            # half-bound to a stale closure.
            async def _boom(*args, **kwargs):
                raise TaiValidationError("reconcile re-register failure")

            monkeypatch.setattr(mgr, "_register", _boom)
            await mgr.reconcile_bases({"weather"})

            assert mgr.is_quarantined("wv")
            assert not mgr.is_registered("wv")

    asyncio.run(run())


def test_rehydrate_quarantines_a_preset_whose_secret_reference_is_unset(
    versioning_pg: FakeVersioningPg, monkeypatch, caplog
):
    async def run():
        # A stored preset whose ``fixed_kwargs`` references an env var that is not set:
        # the bind at rehydrate raises loudly, so the preset is quarantined (never a
        # silent empty bake, never a boot crash) and the reason names the missing var.
        monkeypatch.delenv("TAI_TEST_ABSENT_SECRET", raising=False)
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            await app.presets.store.create_preset(
                PresetSpec(
                    name="secretive",
                    description="d",
                    base_tool="weather",
                    fixed_kwargs={"units": "!ENV ${TAI_TEST_ABSENT_SECRET}"},
                ),
                extensions=[],
                ownership=DEPLOYMENT_PRESET,
            )
            with caplog.at_level(logging.ERROR, logger="tai42_skeleton.presets.manager"):
                await mgr.rehydrate()
            assert mgr.is_quarantined("secretive")
            assert not mgr.is_registered("secretive")
            assert "secretive" not in await app.tools.get_tools()
            assert "TAI_TEST_ABSENT_SECRET" in caplog.text

    asyncio.run(run())


def test_rehydrate_quarantines_a_stored_name_that_violates_the_preset_name_law(versioning_pg: FakeVersioningPg, caplog):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            # A stored row whose name the preset-name law refuses (a path separator) reaches
            # rehydrate through the generic store, as a restored backup writes it.
            await store_preset_body("a/b", "weather")
            with caplog.at_level(logging.ERROR, logger="tai42_skeleton.presets.manager"):
                await mgr.rehydrate()

            assert mgr.is_quarantined("a/b")
            assert mgr.quarantine_reason("a/b") == "its name violates the preset-name law"
            assert not mgr.is_registered("a/b")
            assert "a/b" not in await app.tools.get_tools()
            assert "a/b" in caplog.text

    asyncio.run(run())


def test_rehydrate_quarantines_an_output_schema_beside_a_shape_declaring_extension(
    versioning_pg: FakeVersioningPg, caplog
):
    # A stored body (a restored backup, say) setting ``output_schema`` beside an extension entry that
    # declares the output shape is the shape declared twice: quarantined, never bound.
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            body = PresetBody(
                base_tool="weather",
                description="d",
                fixed_kwargs={},
                extensions=[["shaped"]],
                output_schema={"type": "object", "properties": {}},
            )
            await app.versioning.store.create("preset", "twice", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS)
            with caplog.at_level(logging.ERROR, logger="tai42_skeleton.presets.manager"):
                await mgr.rehydrate()

            assert mgr.is_quarantined("twice")
            assert mgr.quarantine_reason("twice") == (
                "output_schema field conflicts with an explicit output-schema-declaring extension entry; "
                "declare the output shape in exactly one place"
            )
            assert "twice" not in await app.tools.get_tools()

    asyncio.run(run())


_OPEN_SCHEMA = {"type": "object", "properties": {"where": {"type": "string"}}, "required": ["where"]}


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        (
            {"input_schema": _OPEN_SCHEMA, "extensions": [["exta"]]},
            'input_schema cannot be presented to the preset\'s extensions: the schema must set "additionalProperties": '
            "false",
        ),
        ({"input_map": "{payload: .}"}, "an input map needs an input schema that describes what the caller sends"),
        ({"output_map": "{"}, "output_map is refused: "),
        (
            {"output_map": {"id": "no-such-program"}},
            "preset 'stored' output_map references stored id 'no-such-program', which could not be fetched",
        ),
    ],
)
def test_rehydrate_quarantines_a_stored_body_its_input_or_output_rules_refuse(
    versioning_pg: FakeVersioningPg, caplog, monkeypatch: pytest.MonkeyPatch, over, reason
):
    # A stored body (a restored backup, say) the preset's input and output rules refuse is
    # quarantined with the rule's own text, never bound. The store is empty, so a by-id map
    # names a template that is not stored.

    async def run():
        async with app.app_context(_manifest()):
            monkeypatch.setattr(app._storage_registry, "_provider", InMemoryBytesStorage({}))
            mgr = app.preset_manager
            body = PresetBody(base_tool="payload_echo", description="d", fixed_kwargs={"tag": "t1"}, **over)
            await app.versioning.store.create("preset", "stored", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS)
            with caplog.at_level(logging.ERROR, logger="tai42_skeleton.presets.manager"):
                await mgr.rehydrate()

            assert mgr.is_quarantined("stored")
            assert (mgr.quarantine_reason("stored") or "").startswith(reason)
            assert not mgr.is_registered("stored")
            assert "stored" not in await app.tools.get_tools()

    asyncio.run(run())


def test_rehydrate_binds_a_preset_over_a_live_tool_that_took_a_stored_preset_s_name(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            await store_preset_body("weather", "echo")
            await store_preset_body("over", "weather", {"units": "v"})
            await mgr.rehydrate()

            assert mgr.is_quarantined("weather")
            assert not mgr.is_quarantined("over")
            assert await app.tools.run_tool("over", {"city": "x"}) == {"city": "x", "units": "v"}

    asyncio.run(run())


def test_rehydrate_conflicts_a_displaced_key_by_its_form(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            await store_preset_body("relay~1", "weather")
            await mgr.rehydrate()

            # The second key is one this worker has read no record of.
            for key in ("relay~1", "relay~2"):
                assert mgr.is_quarantined(key)
                assert mgr.quarantine_reason(key) == "its name 'relay' is taken"
                assert mgr.displaced_from(key) == "relay"
            assert mgr.quarantined_names() == {"relay~1"}
            assert "relay~1" not in await app.tools.get_tools()
            with pytest.raises(ValueError, match="invalid preset name 'relay~1'"):
                await mgr.reload("relay~1")

    asyncio.run(run())


@pytest.mark.parametrize("seeded_as", [None, "elsewhere"])
def test_rehydrate_displaces_a_preset_whose_name_a_seed_holds_unless_the_seed_wrote_it(
    versioning_pg: FakeVersioningPg, seeded_as: str | None
):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            for name, mark in (("relay", seeded_as), ("status", "status")):
                app.presets.register_seed(PresetSeed(name=name, description="d", base_tool="weather"))
                await store_preset_body(name, "weather", ownership={**DEPLOYMENT_PRESET_FIELDS, "seeded_as": mark})
            await mgr.rehydrate()

            assert mgr.registered_names() == {"status"}
            assert mgr.quarantined_names() == {"relay"}
            assert mgr.displaced_from("relay") == "relay"
            assert "relay" not in await app.tools.get_tools()

    asyncio.run(run())


def test_rehydrate_one_binds_a_stored_preset_whose_cause_is_gone(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            await store_preset_body("late", "absent_tool")
            await mgr.rehydrate()

            async def absent_tool(text: str) -> str:
                """Answer the text."""
                return text

            app.tools.tool(absent_tool, force=True)
            await mgr.rehydrate_one("late")
            assert mgr.is_registered("late")
            assert not mgr.is_quarantined("late")

    asyncio.run(run())


def test_a_bound_preset_answers_the_record_it_was_built_from(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            await store_preset_body("wv", "weather", {"units": "v"})
            record = await app.presets.store.get_preset("wv")
            await mgr.rehydrate()
            assert mgr.bound_record_id("wv") == record.id

            # Another record of the same body takes the name.
            await app.versioning.store.delete("preset", "wv")
            await store_preset_body("wv", "weather", {"units": "v"})
            again = await app.presets.store.get_preset("wv")
            assert again.id != record.id
            await mgr.reload("wv")
            assert mgr.bound_record_id("wv") == again.id
            assert mgr.bound_record_id("absent") is None

    asyncio.run(run())


def test_rehydrate_names_a_refused_extension_combo_as_the_reason(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            body = PresetBody(base_tool="weather", description="d", fixed_kwargs={}, extensions=[["absent_ext"]])
            await app.versioning.store.create("preset", "wv", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS)
            await mgr.rehydrate()
            reason = mgr.quarantine_reason("wv")
            assert reason is not None
            assert "absent_ext" in reason

    asyncio.run(run())


@pytest.mark.parametrize(
    ("base", "reason"),
    [
        ("gone", "tool gone does not exist (deleted)"),
        ("other__gone", "tool other__gone does not exist (deleted)"),
        ("remote_box__gone", "its base tool 'remote_box__gone' is not a registered tool"),
    ],
)
def test_a_missing_base_reads_deleted_where_no_holder_stands_under_its_name(
    versioning_pg: FakeVersioningPg, monkeypatch: pytest.MonkeyPatch, base: str, reason: str
):
    async def run():
        async with app.app_context(_manifest()):
            entry = TaiMCPConfig(title="Remote-Box", include=[], config=MCPConfig(type="http", url="http://x/mcp"))
            monkeypatch.setattr(app._require_manifest(), "mcp", [entry])
            await store_preset_body("over", base)
            await app.preset_manager.rehydrate()
            assert app.preset_manager.quarantine_reason("over") == reason

    asyncio.run(run())


def test_reconcile_binds_a_conflicted_preset_whose_base_is_back(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            await store_preset_body("late", "back_tool")
            await store_preset_body("other", "absent_tool")
            await mgr.rehydrate()
            assert mgr.quarantined_names() == {"late", "other"}

            async def back_tool(text: str) -> str:
                """Answer the text."""
                return text

            app.tools.tool(back_tool, force=True)
            await mgr.reconcile_bases({"back_tool"})
            assert await app.tools.run_tool("late", {"text": "hi"}) == "hi"
            assert mgr.quarantined_names() == {"other"}

    asyncio.run(run())


def test_reconcile_binds_a_displaced_preset_once_the_tool_of_its_name_is_gone(versioning_pg: FakeVersioningPg):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            await store_preset_body("weather", "echo")
            await mgr.rehydrate()
            assert mgr.is_quarantined("weather")
            app.tools.unregister_tool_base("weather")
            app.tools.remove_tool("weather")
            await mgr.reconcile_bases({"weather"})
            assert await app.tools.run_tool("weather", {"text": "hi"}) == "hi"
            assert mgr.quarantined_names() == frozenset()

    asyncio.run(run())


def test_rehydrate_goes_on_past_a_record_deleted_while_it_reads(
    versioning_pg: FakeVersioningPg, monkeypatch: pytest.MonkeyPatch
):
    async def run():
        async with app.app_context(_manifest()):
            mgr = app.preset_manager
            app.presets.register_seed(PresetSeed(name="relay", description="d", base_tool="weather"))
            await store_preset_body("relay", "weather")
            await store_preset_body("wv", "weather")

            async def deleted_meanwhile(name: str) -> PresetOwnership:
                raise PresetNotFoundError(name)

            monkeypatch.setattr(PresetStoreView, "preset_ownership", staticmethod(deleted_meanwhile))
            await mgr.rehydrate()
            assert mgr.registered_names() == {"wv"}

    asyncio.run(run())
