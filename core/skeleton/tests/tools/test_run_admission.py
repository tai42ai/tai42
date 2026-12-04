"""The door admission at the outermost dispatch, and the run kind a tool declares — through test-only tools.

Every tool call reaches the ``run_tool`` seam; its outermost dispatch reads the door context the
entering door deposited, the run kind the dispatched tool declares, and the door's ``may_start``.
A nested dispatch reads none of it.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration, DoorMayNotStartError, DoorRunKind, MissingDoorContextError
from tai42_contract.states import StateContext
from tai42_contract.tools import TOOL_META_RUN_KIND, UndeclarableRunKindError
from tai42_kit.doors import register_door
from tests.app._fixtures.replayed_runs import REPLAYED_RUNS

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools.binding.surface import remove_surface_tool
from tai42_skeleton.tools.run_admission import detached_submit_run

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "as_the_platform")

tai42_app.bind(app)

_TOOLS = "tests.app._fixtures.run_kind_tools"
_EXTENSIONS = "tests.app._fixtures.pause_extensions"
# A BACKEND-kind extension: its branch relocates the body's execution.
_RELOCATING_EXTENSIONS = "tests.app._fixtures.relocate_ext"


@pytest.fixture(autouse=True)
def _clean_server():
    async def _clear() -> None:
        provider = app._fast_mcp.local_provider
        for tool in list(await provider.list_tools()):
            remove_surface_tool(app._fast_mcp, tool.name)

    asyncio.run(_clear())
    yield
    asyncio.run(_clear())


def _manifest(module: str = _TOOLS, extensions: dict[str, list[list[str]]] | None = None) -> Manifest:
    return Manifest.model_validate(
        {
            "extensions_modules": [_EXTENSIONS, _RELOCATING_EXTENSIONS],
            "tools": [{"title": "run-kinds", "module": module, "extensions": extensions or {}}],
        }
    )


def _door(name: str, *may_start: DoorRunKind) -> str:
    register_door(DoorDeclaration(name=name, identity="caller", thread="none", may_start=may_start, owner=__name__))
    return name


def _through(door: str) -> StateContext:
    return StateContext(door=door, candidates=None, thread=None)


def _run(coro_factory: Any) -> Any:
    async def run() -> Any:
        async with app.app_context(_manifest()):
            return await coro_factory()

    return asyncio.run(run())


# --- the door admission ---------------------------------------------------------------------


def test_a_dispatch_under_no_door_context_is_refused_before_the_door_registry_is_read(monkeypatch):
    import tai42_skeleton.tools.run_admission as admission

    def registry_read(name: str) -> DoorDeclaration:
        raise AssertionError(f"the door registry was read for {name!r}")

    monkeypatch.setattr(admission, "lookup_door", registry_read)

    async def dispatch() -> None:
        with pytest.raises(MissingDoorContextError):
            await app.tools.run_tool("plain_job", {"q": "x"})

    _run(dispatch)


def test_a_door_whose_may_start_lacks_the_run_is_refused_with_the_seam_words():
    async def dispatch() -> None:
        door = _door("test:starts-nothing")
        with state_context(_through(door)), pytest.raises(DoorMayNotStartError) as caught:
            await app.tools.run_tool("plain_job", {"q": "x"})
        assert (
            str(caught.value)
            == "a tool-run started through door test:starts-nothing, which is not declared to start it"
        )

    _run(dispatch)


def test_a_door_the_registry_does_not_hold_is_refused_with_the_seam_words():
    async def dispatch() -> None:
        with state_context(_through("test:never-declared")), pytest.raises(DoorMayNotStartError) as caught:
            await app.tools.run_tool("plain_job", {"q": "x"})
        assert (
            str(caught.value)
            == "a tool-run started through door test:never-declared, which is not declared to start it"
        )

    _run(dispatch)


def test_a_model_call_is_admitted_where_may_start_holds_it_and_refused_where_it_does_not():
    async def dispatch() -> tuple[Any, str]:
        admitting = _door("test:model-call", "model-call")
        refusing = _door("test:tool-run-only", "tool-run")
        with state_context(_through(admitting)):
            admitted = await app.tools.run_tool("model_job", {"q": "x"})
        with state_context(_through(refusing)), pytest.raises(DoorMayNotStartError) as caught:
            await app.tools.run_tool("model_job", {"q": "x"})
        return admitted, str(caught.value)

    admitted, refusal = _run(dispatch)
    assert admitted == "x"
    assert refusal == "a model-call started through door test:tool-run-only, which is not declared to start it"


def test_a_background_submit_detached_run_is_checked_as_tool_submit_and_every_other_as_tool_run():
    async def dispatch() -> tuple[str, Any, Any]:
        runs_only = _door("test:runs-only", "tool-run")
        submits = _door("test:submits", "tool-submit")
        with state_context(_through(runs_only)), detached_submit_run(), pytest.raises(DoorMayNotStartError) as caught:
            await app.tools.run_tool("plain_job", {"q": "x"})
        with state_context(_through(submits)), detached_submit_run():
            submitted = await app.tools.run_tool("plain_job", {"q": "x"})
        with state_context(_through(runs_only)):
            ran = await app.tools.run_tool("plain_job", {"q": "x"})
        return str(caught.value), submitted, ran

    refusal, submitted, ran = _run(dispatch)
    assert refusal == "a tool-submit started through door test:runs-only, which is not declared to start it"
    assert (submitted, ran) == ("x", "x")


def test_a_background_submit_of_a_model_call_is_checked_as_the_model_call():
    async def dispatch() -> tuple[Any, str]:
        both = _door("test:submits-model-calls", "tool-submit", "model-call")
        submits_only = _door("test:submits-tools", "tool-submit")
        with state_context(_through(both)), detached_submit_run():
            submitted = await app.tools.run_tool("model_job", {"q": "x"})
        with (
            state_context(_through(submits_only)),
            detached_submit_run(),
            pytest.raises(DoorMayNotStartError) as caught,
        ):
            await app.tools.run_tool("model_job", {"q": "x"})
        return submitted, str(caught.value)

    submitted, refusal = _run(dispatch)
    assert submitted == "x"
    assert refusal == "a model-call started through door test:submits-tools, which is not declared to start it"


def test_a_lost_submits_crash_resume_re_drive_is_checked_as_tool_submit(monkeypatch: pytest.MonkeyPatch):
    from tai42_skeleton.authz.identity import INTERNAL_PRINCIPAL
    from tai42_skeleton.operations.tool_runs import reconcile

    async def rebuilt(_key: str) -> Any:
        return INTERNAL_PRINCIPAL

    monkeypatch.setattr(reconcile, "_rebuild_crash_resume_identity", rebuilt)
    REPLAYED_RUNS.clear()

    async def dispatch() -> None:
        submits_only = _door("test:submits-only", "tool-submit")
        record = {
            "tool_name": "replayed_job",
            "arguments": '{"q": "replayed"}',
            "principal": "alice",
            "state_context": _through(submits_only).model_dump_json(),
        }
        await reconcile._crash_resume("r-lost", record)

    _run(dispatch)
    assert REPLAYED_RUNS == ["replayed"]


def test_a_nested_dispatch_reads_no_door_context_and_meets_no_door_check():
    async def dispatch() -> Any:
        door = _door("test:tool-runs", "tool-run")
        with state_context(_through(door)):
            # The nested dispatch is a model-call run kind the door may not start: read nothing, refuse nothing.
            return await app.tools.run_tool("relay_job", {"target": "model_job"})

    assert _run(dispatch) == "nested"


# --- the declared run kind ------------------------------------------------------------------


def test_the_run_kind_is_read_from_the_declaration_through_presets_and_branches():
    async def answers() -> dict[str, str]:
        async with app.app_context(_manifest(extensions={"model_job": [["plainwrap"], ["relocate"]]})):
            await app.preset_manager.register("saved_model_call", "model_job", {}, [], "d")
            await app.preset_manager.register("saved_plain", "plain_job", {}, [], "d")
            await app.preset_manager.register("saved_branch", "model_job_plainwrap", {}, [], "d")
            await app.preset_manager.register("saved_relocated", "model_job_relocate", {}, [], "d")
            names = [
                "model_job",
                "plain_job",
                "model_job_plainwrap",
                "model_job_relocate",
                "saved_model_call",
                "saved_plain",
                "saved_branch",
                "saved_relocated",
                "no_such_tool",
            ]
            return {name: await app.tools.run_kind(name) for name in names}

    assert asyncio.run(answers()) == {
        "model_job": "model-call",
        "plain_job": "tool",
        "model_job_plainwrap": "model-call",
        # A branch that relocates execution is a tool run: its body's kind is read where it runs.
        "model_job_relocate": "tool",
        "saved_model_call": "model-call",
        "saved_plain": "tool",
        "saved_branch": "model-call",
        "saved_relocated": "tool",
        "no_such_tool": "tool",
    }


def test_a_relocating_branch_of_a_model_call_tool_is_admitted_as_a_tool_run_where_may_start_holds_tool_run(
    monkeypatch: pytest.MonkeyPatch,
):
    import tai42_skeleton.tools.dispatch_scope as scope_module

    admitted: list[tuple[str, str]] = []
    real = scope_module.admit_outermost_dispatch

    async def recording(key: str, run_kind: Any) -> Any:
        outcome = await real(key, run_kind)
        admitted.append((key, outcome.kind))
        return outcome

    monkeypatch.setattr(scope_module, "admit_outermost_dispatch", recording)

    async def dispatch() -> None:
        async with app.app_context(_manifest(extensions={"model_job": [["relocate"]]})):
            door = _door("test:tool-run-management", "tool-run")
            with state_context(_through(door)):
                await app.tools.run_tool("model_job_relocate", {"q": "x"})

    asyncio.run(dispatch())
    assert admitted == [("model_job_relocate", "tool")]


def test_a_registration_declaring_another_run_kind_is_refused():
    async def boot() -> None:
        async with app.app_context(_manifest("tests.app._fixtures.run_kind_refused_tools")):
            pass

    with pytest.raises(Exception) as caught:  # noqa: PT011 - the boot wraps the registration's refusal
        asyncio.run(boot())
    chain: BaseException | None = caught.value
    while chain is not None and not isinstance(chain, UndeclarableRunKindError):
        chain = chain.__cause__ or chain.__context__
    assert isinstance(chain, UndeclarableRunKindError)
    assert chain.tool == "wrong_kind_job"


def test_an_operation_tool_face_carries_its_operations_declared_run_kind_after_projection():
    from tai42_contract.manifest import ApiToolsConfig

    from tai42_skeleton.operations.decorator import operation
    from tai42_skeleton.operations.projection import project_operations
    from tai42_skeleton.operations.registry import OperationRegistry

    registry = OperationRegistry()

    @operation(name="call_model", summary="A model call", tags=["t"], run_kind="model-call", registry=registry)
    async def call_model() -> dict[str, str]:
        return {"status": "ok"}

    @operation(name="plain_op", summary="A plain operation", tags=["t"], registry=registry)
    async def plain_op() -> dict[str, str]:
        return {"status": "ok"}

    async def answers() -> dict[str, Any]:
        async with app.app_context(_manifest()):
            project_operations(app, ApiToolsConfig(include=["call_model", "plain_op"]), registry=registry)
            listed = await app.tools.get_tools()
            return {
                "meta": listed["call_model"].meta,
                "kinds": {name: await app.tools.run_kind(name) for name in ("call_model", "plain_op")},
            }

    result = asyncio.run(answers())
    assert result["meta"] == {TOOL_META_RUN_KIND: "model-call"}
    assert result["kinds"] == {"call_model": "model-call", "plain_op": "tool"}
