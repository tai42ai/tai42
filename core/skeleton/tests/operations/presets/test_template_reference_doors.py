"""Oracles for the stored-template ids the write doors check before they store anything.

A preset's schema ids are checked with its base tool, before any render; the ids a blob
names (through its base's declared ``template_refs`` extractor, else the base's input
annotations) are checked in the same walk that reads its tool names, at the preset, hook
and schedule doors. A miss is one 400 line per id, and a refused write stores nothing.
"""

from __future__ import annotations

import importlib
import logging
import re
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.backend import CrontabCadence
from tai42_contract.hooks import HookParams
from tai42_contract.manifest import ExtensionElement
from tai42_contract.template import TemplatedText, TemplateNotFoundError
from tai42_contract.tools import ReferenceHolder, TemplateRef
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.app import instance, template_delete_referees
from tai42_skeleton.hooks import cache as hooks_cache
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import hooks as hooks_ops
from tai42_skeleton.operations import schedules as schedules_ops
from tai42_skeleton.operations.errors import BadRequestError, OperationFailedError
from tai42_skeleton.operations.presets.create import create_preset
from tai42_skeleton.operations.presets.read import list_versions
from tai42_skeleton.operations.presets.validate import validate_preset, validate_version
from tai42_skeleton.operations.presets.versions import rollback_preset, save_version
from tai42_skeleton.operations.reference_graph import ExtractorFaultError, kwargs_references
from tai42_skeleton.routers.tool_runs_settings import ToolRunsSettings

from ..._coroutine_running import run_within
from ..._fakes.app_storage import install_app_storage
from ..._fakes.hook_runs import HookRunsHarness
from ..._fakes.stored_file_ownership import MemoryStoredFileOwnership, StoredFilesStorage, install_stored_file_ownership
from ..._fakes.tool_runs_redis import FakeRedis
from ..._fakes.tool_runs_wiring import wire_tool_runs
from .conftest import _create, preset_stored

pytestmark = pytest.mark.usefixtures("door_context", "access_control_off")

_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures", "tests.app._fixtures.schedule_ext"],
    "tools": [
        {
            "title": "fx",
            "module": "tests.presets._fixtures",
            "include": ["weather", "echo", "plan_tool", "payload_echo"],
            "extensions": {"echo": [["jqpass"]]},
        },
        {"title": "slots", "module": "tests.tools._template_slot_fixtures", "include": ["render_prompt"]},
        {
            "title": "refs",
            "module": "tests.presets._ref_fixtures",
            "include": ["jq_refs_tool", "jq_shape_tool", "jq_keyerror_tool", "jq_str_tool", "keyerror_refs_tool"],
        },
        {
            "title": "sched",
            "module": "tests.app._fixtures.schedule_tools",
            "include": [
                "backend_list_schedules",
                "backend_get_schedule",
                "backend_delete_schedule",
            ],
        },
    ],
}

_SCHEMA_MISS = "stored id 'schemas/missing' at output_schema is not a stored template"
_PROMPT_MISS = "stored id 'prompts/missing' at instructions is not a stored template"
_JQ_MISS = "stored id 'jq/missing' at jq_expression is not a stored template"


def _manifest() -> Manifest:
    return Manifest.model_validate(_MANIFEST)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> StoredFilesStorage:
    provider = StoredFilesStorage(install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership()))
    provider.stage_stored_file("schemas/out", b'{"type": "object"}', "application/json")
    install_app_storage(monkeypatch, provider)
    return provider


async def _versions(name: str) -> list[int]:
    return [row["version"] for row in await list_versions(name=name)]


async def _save(name: str, **over: Any) -> dict[str, Any]:
    return await save_version(
        name=name,
        **over,
    )


async def _refused(write: Any) -> str:
    with pytest.raises(BadRequestError) as caught:
        await write
    return caught.value.message


# -- a preset's schema ids, before any render ---------------------------------------------


def test_a_missing_schema_id_is_refused_before_the_render_at_create(versioning_pg, store) -> None:
    async def body() -> None:
        assert await _refused(_create("p", output_schema={"id": "schemas/missing"})) == _SCHEMA_MISS
        assert not await preset_stored("p")
        verdict = await validate_preset(
            name="p",
            base_tool="weather",
            description="d",
            output_schema={"id": "schemas/missing"},
        )
        assert verdict == {"valid": False, "error": _SCHEMA_MISS}

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.parametrize("field", ["input_map", "output_map"])
def test_a_map_including_an_absent_file_under_ignore_missing_is_stored(versioning_pg, store, field: str) -> None:
    async def body() -> None:
        fields: dict[str, Any] = {
            "input_schema": {"type": "object"},
            field: TemplatedText(content="{% include 'maps/absent' ignore missing %}."),
        }
        await create_preset(
            name="p",
            base_tool="payload_echo",
            description="d",
            fixed_kwargs={},
            extensions=[],
            output_schema=None,
            **fields,
        )
        await _save("p", **fields)
        await rollback_preset(name="p", version=1)
        assert await _versions("p") == [1, 2]

    run_within(instance.app.app_context(_manifest()), body)


def test_a_missing_base_and_a_missing_schema_id_answer_both_lines(versioning_pg, store) -> None:
    async def body() -> None:
        message = await _refused(_create("p", base_tool="ghost", output_schema={"id": "schemas/missing"}))
        assert message == f"base tool 'ghost' is not a registered tool\n{_SCHEMA_MISS}"

    run_within(instance.app.app_context(_manifest()), body)


def test_a_missing_schema_id_is_refused_at_save_version_and_validate(versioning_pg, store) -> None:
    async def body() -> None:
        await _create("p", output_schema={"id": "schemas/out"})
        assert await _refused(_save("p", output_schema={"id": "schemas/missing"})) == _SCHEMA_MISS
        assert await _versions("p") == [1]
        verdict = await validate_version(name="p", output_schema={"id": "schemas/missing"})
        assert verdict == {"valid": False, "error": _SCHEMA_MISS}

    run_within(instance.app.app_context(_manifest()), body)


def test_a_rollback_to_a_version_whose_schema_id_is_gone_is_refused(versioning_pg, store) -> None:
    async def body() -> None:
        store.stage_stored_file("schemas/missing", b'{"type": "object"}', "application/json")
        await _create("p", output_schema={"id": "schemas/missing"})
        await _save("p", output_schema=None)
        await store.delete("schemas/missing")
        assert await _refused(rollback_preset(name="p", version=1)) == _SCHEMA_MISS
        assert (await instance.app.presets.store.get_preset("p")).active_version == 2

    run_within(instance.app.app_context(_manifest()), body)


# -- a base tool's declared template extractor ---------------------------------------------


_EXTRACTED_MISS = "stored id 'jq/missing' at item 'fetch' expr is not a stored template"
_COMPOSED = {"plan": {"steps": [{"id": "a", "tool": "jq_refs_tool", "tool_kwargs": {}}]}}


def test_a_declared_extractor_names_its_ids_at_its_sites(versioning_pg, store) -> None:
    async def body() -> None:
        assert await _refused(_create("p", base_tool="jq_refs_tool")) == _EXTRACTED_MISS
        message = await _refused(_create("q", base_tool="plan_tool", fixed_kwargs=_COMPOSED))
        assert (
            message == "stored id 'jq/missing' at step 'a' > tool_kwargs > item 'fetch' expr is not a stored template"
        )
        assert not await preset_stored("p")
        assert not await preset_stored("q")
        store.stage_stored_file("jq/missing", b".")
        await _create("p", base_tool="jq_refs_tool")

    run_within(instance.app.app_context(_manifest()), body)


def test_the_hook_and_schedule_doors_read_a_declared_extractor(versioning_pg, store, hooks_manager, scheduled) -> None:
    async def body() -> None:
        hook = hooks_ops.register_hook(
            name="h", topic="events", target_kind="tool", target_name="plan_tool", runs_as=None, tool_kwargs=_COMPOSED
        )
        site = "tool_kwargs > step 'a' > tool_kwargs > item 'fetch' expr"
        chained = f"stored id 'jq/missing' at {site} is not a stored template"
        assert await _refused(hook) == chained
        assert await _refused(schedules_ops.create_schedule("tool", "jq_refs_tool", {})) == (
            "stored id 'jq/missing' at tool_kwargs > item 'fetch' expr is not a stored template"
        )
        assert await hooks_manager.list_hooks() == {}
        assert scheduled == []

    run_within(instance.app.app_context(_manifest()), body)


def test_a_template_extractor_value_error_is_a_400(versioning_pg, store) -> None:
    async def body() -> None:
        assert await _refused(_create("p", base_tool="jq_shape_tool")) == "graph must be an object"
        verdict = await validate_preset(name="p", base_tool="jq_shape_tool", description="d")
        assert verdict == {"valid": False, "error": "graph must be an object"}

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.parametrize(
    ("base", "error"),
    [
        ("jq_keyerror_tool", "template_refs extractor of base tool 'jq_keyerror_tool' raised KeyError"),
        (
            "jq_str_tool",
            "template_refs extractor of base tool 'jq_str_tool' returned a str entry, not a TemplateRef",
        ),
    ],
)
def test_a_broken_template_extractor_is_a_500_storing_nothing(
    versioning_pg, store, caplog, base: str, error: str
) -> None:
    async def body() -> None:
        with caplog.at_level(logging.ERROR), pytest.raises(OperationFailedError) as caught:
            await _create("p", base_tool=base)
        assert caught.value.message == error
        assert not await preset_stored("p")
        assert [r for r in caplog.records if r.levelno == logging.ERROR and r.getMessage() == error]

    run_within(instance.app.app_context(_manifest()), body)


# -- a model call's input annotations --------------------------------------------------------


def test_a_saved_model_call_naming_a_missing_prompt_is_refused(versioning_pg, store) -> None:
    async def body() -> None:
        missing = {"instructions": {"id": "prompts/missing"}}
        assert await _refused(_create("p", base_tool="model_call", fixed_kwargs=missing)) == _PROMPT_MISS
        assert not await preset_stored("p")
        verdict = await validate_preset(name="p", base_tool="model_call", description="d", fixed_kwargs=missing)
        assert verdict == {"valid": False, "error": _PROMPT_MISS}
        await _create("p", base_tool="model_call")
        assert await _refused(_save("p", fixed_kwargs=missing)) == _PROMPT_MISS
        assert await _versions("p") == [1]

    run_within(instance.app.app_context(_manifest()), body)


def test_a_saved_model_call_rollback_to_a_gone_prompt_is_refused(versioning_pg, store) -> None:
    async def body() -> None:
        store.stage_stored_file("prompts/missing", b"be brief")
        await _create("p", base_tool="model_call", fixed_kwargs={"instructions": {"id": "prompts/missing"}})
        await _save("p", fixed_kwargs={})
        await store.delete("prompts/missing")
        assert await _refused(rollback_preset(name="p", version=1)) == _PROMPT_MISS

    run_within(instance.app.app_context(_manifest()), body)


def test_a_nested_prompt_is_read_at_its_place(versioning_pg, store) -> None:
    async def body() -> None:
        nested = {"input": {"text": {"id": "prompts/missing"}}}
        assert await _refused(_create("p", base_tool="model_call", fixed_kwargs=nested)) == (
            "stored id 'prompts/missing' at input.text is not a stored template"
        )

    run_within(instance.app.app_context(_manifest()), body)


def test_a_prompt_stored_only_as_a_locale_variant_is_refused(versioning_pg, store) -> None:
    async def body() -> None:
        missing = {"instructions": {"id": "prompts/missing"}}
        store.stage_stored_file("prompts/missing@he", b"shalom")
        assert await _refused(_create("p", base_tool="model_call", fixed_kwargs=missing)) == _PROMPT_MISS
        store.stage_stored_file("prompts/missing", b"hello")
        await _create("p", base_tool="model_call", fixed_kwargs=missing)
        await _create("q", base_tool="model_call", fixed_kwargs={"instructions": {"content": "inline"}})

    run_within(instance.app.app_context(_manifest()), body)


def test_the_hook_and_schedule_doors_read_a_model_calls_prompt(versioning_pg, store, hooks_manager, scheduled) -> None:
    async def body() -> None:
        missing = {"instructions": {"id": "prompts/missing"}}
        hook = hooks_ops.register_hook(
            name="h", topic="events", target_kind="tool", target_name="model_call", runs_as=None, tool_kwargs=missing
        )
        line = "stored id 'prompts/missing' at tool_kwargs > instructions is not a stored template"
        assert await _refused(hook) == line
        assert await _refused(schedules_ops.create_schedule("tool", "model_call", missing)) == line
        assert await hooks_manager.list_hooks() == {}
        assert scheduled == []

    run_within(instance.app.app_context(_manifest()), body)


# -- an extension branch's own fields ------------------------------------------------------


def test_a_branch_tools_own_template_field_is_read_at_every_door(
    versioning_pg, store, hooks_manager, scheduled
) -> None:
    async def body() -> None:
        blob = {"jq_expression": {"id": "jq/missing"}}
        hook = hooks_ops.register_hook(
            name="h", topic="events", target_kind="tool", target_name="echo_jqpass", runs_as=None, tool_kwargs=blob
        )
        line = "stored id 'jq/missing' at tool_kwargs > jq_expression is not a stored template"
        assert await _refused(hook) == line
        assert await _refused(schedules_ops.create_schedule("tool", "echo_jqpass", blob)) == line
        assert await hooks_manager.list_hooks() == {}
        assert scheduled == []
        assert await _refused(_create("p", base_tool="echo_jqpass", fixed_kwargs=blob)) == _JQ_MISS
        verdict = await validate_preset(name="p", base_tool="echo_jqpass", description="d", fixed_kwargs=blob)
        assert verdict == {"valid": False, "error": _JQ_MISS}
        store.stage_stored_file("jq/missing", b".")
        await hooks_ops.register_hook(
            name="h", topic="events", target_kind="tool", target_name="echo_jqpass", runs_as=None, tool_kwargs=blob
        )
        await schedules_ops.create_schedule("tool", "echo_jqpass", blob)
        await _create("p", base_tool="echo_jqpass", fixed_kwargs=blob)
        assert scheduled != []

    run_within(instance.app.app_context(_manifest()), body)


def test_a_branch_preset_save_version_and_rollback_read_its_own_field(versioning_pg, store) -> None:
    async def body() -> None:
        blob = {"jq_expression": {"id": "jq/missing"}}
        await _create("p", base_tool="echo_jqpass")
        assert await _refused(_save("p", fixed_kwargs=blob)) == _JQ_MISS
        store.stage_stored_file("jq/missing", b".")
        await _save("p", fixed_kwargs=blob)
        await _save("p", fixed_kwargs={})
        await store.delete("jq/missing")
        assert await _refused(rollback_preset(name="p", version=2)) == _JQ_MISS

    run_within(instance.app.app_context(_manifest()), body)


# -- the reader a plugin asks ----------------------------------------------------------------


def test_the_reader_answers_a_model_calls_ids_in_walk_order_stored_or_not(versioning_pg, store) -> None:
    async def body() -> None:
        tools = instance.app.tools
        blob = {"input": {"text": {"id": "prompts/a"}}, "instructions": {"id": "prompts/b"}}
        expected = [
            TemplateRef(id="prompts/a", site="input.text"),
            TemplateRef(id="prompts/b", site="instructions"),
        ]
        assert await tools.kwargs_template_refs("model_call", blob) == expected
        store.stage_stored_file("prompts/a", b"a")
        assert await tools.kwargs_template_refs("model_call", blob) == expected
        assert await tools.kwargs_template_refs("model_call", {"instructions": {"content": "x"}}) == []
        assert await tools.kwargs_template_refs("model_call", {}) == []
        await _create("plain", base_tool="model_call")
        assert await tools.kwargs_template_refs("plain", blob) == expected

    run_within(instance.app.app_context(_manifest()), body)


def test_the_reader_reads_a_branch_and_a_declared_extractor(versioning_pg, store) -> None:
    async def body() -> None:
        tools = instance.app.tools
        assert await tools.kwargs_template_refs("echo_jqpass", {"jq_expression": {"id": "jq/x"}}) == [
            TemplateRef(id="jq/x", site="jq_expression")
        ]
        assert await tools.kwargs_template_refs("jq_refs_tool", {"prompt": {"id": "t/one"}}) == [
            TemplateRef(id="jq/missing", site="item 'fetch' expr")
        ]

    run_within(instance.app.app_context(_manifest()), body)


def test_the_reader_chains_an_inline_presets_site_as_the_walk_does(versioning_pg, store, monkeypatch) -> None:
    async def body() -> None:
        inline = {"presets": [{"name": "fetcher", "description": "d", "base_tool": "jq_refs_tool"}]}
        refs = await instance.app.tools.kwargs_template_refs("model_call", inline)
        assert refs == [TemplateRef(id="jq/missing", site="presets[0] > tool_kwargs > item 'fetch' expr")]
        walked = await kwargs_references("model_call", inline, "kwargs", body_root=True)
        assert [(ref.name, ref.site) for ref in walked if ref.registry == "template"] == [
            (ref.id, ref.site) for ref in refs
        ]
        held = await _hook_held(monkeypatch, "model_call", inline)
        assert [holder.locator["site"] for holder in held["jq/missing"]] == [ref.site for ref in refs]

    run_within(instance.app.app_context(_manifest()), body)


async def _hook_held(
    monkeypatch: pytest.MonkeyPatch, tool: str, tool_kwargs: dict[str, Any]
) -> dict[str, list[ReferenceHolder]]:
    """What the hook template-delete referee answers for one stored hook on ``tool``, seeded past the write door."""
    manager = InMemoryHooksManager(HooksSettings())
    params = HookParams(
        owner="k",
        name="h",
        topic="events",
        target_kind="tool",
        target_name=tool,
        runs_as="k",
        runs_as_fingerprint="fp",
        tool_kwargs=tool_kwargs,
    )
    await manager._store_hook(params)
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: manager)
    return await template_delete_referees._hook_referee()


def test_the_reader_answers_nothing_for_an_unserved_name(versioning_pg, store, monkeypatch) -> None:
    async def body() -> None:
        blob = {"instructions": {"id": "prompts/a"}}
        assert await instance.app.tools.kwargs_template_refs("ghost", blob) == []
        assert await _hook_held(monkeypatch, "ghost", blob) == {}

    run_within(instance.app.app_context(_manifest()), body)


def test_the_reader_raises_a_value_free_error_and_extractor_faults(versioning_pg, store) -> None:
    async def body() -> None:
        tools = instance.app.tools
        refusal = (
            "instructions is not a valid value for tool 'model_call': "
            "Input should be a valid dictionary or instance of TemplatedText"
        )
        with pytest.raises(ValueError, match=f"^{re.escape(refusal)}$"):
            await tools.kwargs_template_refs("model_call", {"instructions": 5})
        with pytest.raises(
            ExtractorFaultError, match=r"^template_refs extractor of base tool 'jq_keyerror_tool' raised KeyError$"
        ):
            await tools.kwargs_template_refs("jq_keyerror_tool", {})
        with pytest.raises(
            ExtractorFaultError, match=r"^tool_refs extractor of base tool 'keyerror_refs_tool' raised KeyError$"
        ):
            await tools.kwargs_template_refs("keyerror_refs_tool", {})

    run_within(instance.app.app_context(_manifest()), body)


# -- a preset with an authored input: its map is judged at run -------------------------------


_PROMPTED_SCHEMA = {"type": "object", "properties": {"user_message": {"type": "string"}}}
_PROMPTED_MAP = "{user_message: {content: .user_message}}"
_PROMPT_SCHEMA = {
    "type": "object",
    "properties": {"user_message": {"type": "string"}, "prompt": {"type": "string"}},
    "additionalProperties": False,
}
_PROMPT_MAP = "{user_message: {content: .user_message}, system_prompt: {id: .prompt}}"
_RUN_MISS = "references stored id 'prompts/missing', which could not be fetched: Template 'prompts/missing' not found."
_CRON = CrontabCadence(minute="0", hour="9")


async def _prompted(input_schema: dict[str, Any], input_map: str, extensions: list[list[ExtensionElement]]) -> None:
    await create_preset(
        name="prompted",
        base_tool="render_prompt",
        description="d",
        fixed_kwargs={},
        extensions=extensions,
        output_schema=None,
        input_schema=input_schema,
        input_map=input_map,
    )


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The tool-run store, configured over the in-memory fake, so a hook fire writes its run record."""
    doors = importlib.import_module("tai42_skeleton.operations.tool_runs.doors")
    fake = FakeRedis()
    settings = ToolRunsSettings()

    wire_tool_runs(monkeypatch, client_ctx=client_ctx_yielding(fake), settings=settings)
    monkeypatch.setenv("TAI_TOOL_RUNS_REDIS_URL", "redis://localhost:6379/0")
    return SimpleNamespace(doors=doors)


def test_a_preset_with_an_authored_input_has_its_blob_unread(versioning_pg, store, hooks_manager) -> None:
    async def body() -> None:
        await _prompted(_PROMPTED_SCHEMA, _PROMPTED_MAP, [])
        blob = {"user_message": "hi", "tool_names": "a,b"}
        await hooks_ops.register_hook(
            name="h", topic="events", target_kind="tool", target_name="prompted", runs_as=None, tool_kwargs=blob
        )
        assert list(await hooks_manager.list_hooks()) == ["h"]
        assert await schedules_ops.create_schedule("tool", "prompted", blob) == "system="
        assert await instance.app.tools.kwargs_template_refs("prompted", blob) == []

    run_within(instance.app.app_context(_manifest()), body)


def test_a_template_id_the_map_places_is_judged_at_run(
    versioning_pg, store, hooks_manager, recorded, caplog, monkeypatch
) -> None:
    hook_runs = HookRunsHarness(monkeypatch)
    hook_runs.use(hooks_manager)

    async def body() -> None:
        await _prompted(_PROMPT_SCHEMA, _PROMPT_MAP, [["schedule_task"]])
        blob = {"user_message": "hi", "prompt": "prompts/missing"}
        await hooks_ops.register_hook(
            name="h", topic="events", target_kind="tool", target_name="prompted", runs_as=None, tool_kwargs=blob
        )
        await schedules_ops.create_schedule("tool", "prompted", blob, cadence=_CRON, schedule_name="s")
        with caplog.at_level(logging.ERROR):
            [run_id] = (await hooks_manager.on_event("events", {})).run_ids
            await hook_runs.close()
        runs = [await recorded.doors.get_run(run["run_id"]) for run in await recorded.doors.list_tool_runs("prompted")]
        assert [(run["status"], run["error"]) for run in runs] == [("failed", _RUN_MISS)]
        [hook_run] = [run for run in (await hooks_manager.list_hook_runs(None, 10, None)).items if run.id == run_id]
        hook_error = f"TemplateNotFoundError: {_RUN_MISS}"
        assert (hook_run.status, hook_run.attempts, hook_run.last_error) == ("failed", 1, hook_error)
        assert any(
            r.getMessage().startswith(f"hook run {run_id} (h on events) failed after 1 attempt(s)")
            and r.getMessage().endswith(f": {hook_error}")
            for r in caplog.records
        )
        job = _schedule_backend().store["s"]["kwargs"]
        fired = {key: value for key, value in job.items() if key in blob}
        with pytest.raises(TemplateNotFoundError, match=f"^{re.escape(_RUN_MISS)}$"):
            await instance.app.tools.run_tool("prompted", fired)
        with pytest.raises(OperationFailedError) as caught:
            await schedules_ops.create_schedule("tool", "prompted", blob)
        assert caught.value.message == "schedule creation failed (TemplateNotFoundError)"

    run_within(instance.app.app_context(_manifest()), body)


def _schedule_backend() -> Any:
    return importlib.import_module("tests.app._fixtures.schedule_tools")
