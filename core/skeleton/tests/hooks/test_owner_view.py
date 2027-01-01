"""A hook's programs compose in its owner's view of the jq library, at its write and at each fire, and nothing the
fire starts composes in that view."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.hooks import HookParams
from tai42_contract.template import TemplatedText
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library_provider import current_library

from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings

from .._fakes.hook_runs import MarkRecorder
from .._fakes.jq_owner_views import serve_broken_library, serve_owner_views

_MARKED = "def marked: tostring;"
_FIELDS = ("condition", "start_expr", "cancel_expr", "resume_expr", "extras_expr", "subject.key_expr")


def _hook(owner: str = "alice", **fields: Any) -> HookParams:
    return HookParams.model_validate(
        {
            "owner": owner,
            "name": "h",
            "topic": "t",
            "target_kind": "tool",
            "target_name": "noop",
            "runs_as": "k-fire",
            "runs_as_fingerprint": "fp-fire",
            **fields,
        }
    )


def _calling(field: str, program: str) -> dict[str, Any]:
    text = TemplatedText(content=program)
    if field != "subject.key_expr":
        return {field: text}
    return {"subject": {"target_kind": "tool", "target_name": "assistant", "kind": "person", "key_expr": text}}


async def _fire(hook: HookParams, payload: dict[str, Any]) -> None:
    await InMemoryHooksManager._run_hook(hook, payload, door="hook", idempotency_key="run-1", mark_acted=MarkRecorder())


async def _assert_no_view_bound() -> None:
    with pytest.raises(RuntimeError, match="no view of the jq library is bound"):
        await current_library()


@pytest.mark.usefixtures("process_app_bound")
@pytest.mark.parametrize("write", ["register", "restore"])
@pytest.mark.parametrize("field", _FIELDS)
async def test_a_hook_s_program_is_written_in_its_owner_s_view(field: str, write: str) -> None:
    serve_owner_views(alice=_MARKED)
    manager = InMemoryHooksManager(HooksSettings())

    assert await getattr(manager, write)(_hook(**_calling(field, "marked")))
    with pytest.raises(ValueError, match=rf"{field} is refused: .*marked/0 is not defined"):
        await getattr(manager, write)(_hook("bob", **_calling(field, "marked")))
    assert (await manager.list_hooks())["h"].owner == "alice"


async def test_a_fire_s_programs_run_in_the_hook_owner_s_view_and_its_tool_outside_it(make_app) -> None:
    serve_owner_views(alice=_MARKED)
    app = make_app()
    run_tool = app.tools.run_tool

    async def run_outside_the_view(*args: Any, **kwargs: Any) -> Any:
        await _assert_no_view_bound()
        return await run_tool(*args, **kwargs)

    app.tools.run_tool = run_outside_the_view
    hook = _hook(
        condition=TemplatedText(content='(.n | marked) == "7"'),
        start_expr=TemplatedText(content="{word: (.n | marked)}"),
        **_calling("subject.key_expr", ".n | marked"),
    )

    await _fire(hook, {"n": 7})

    assert app.tools.runs == [("noop", {"word": "7"})]


async def test_a_session_fire_s_start_program_runs_in_the_hook_owner_s_view_and_its_hand_over_outside_it(
    make_app,
) -> None:
    serve_owner_views(alice=_MARKED)
    app = make_app()
    hand_over = app.interactions.hand_over_record_input

    async def hand_over_outside_the_view(fire: Any) -> Any:
        await _assert_no_view_bound()
        return await hand_over(fire)

    app.interactions.hand_over_record_input = hand_over_outside_the_view

    await _fire(
        _hook(target_kind="session", target_name="s-1", start_expr=TemplatedText(content="{text: (.n | marked)}")),
        {"n": 7},
    )

    ((fire, _),) = app.interactions.handed_over
    assert fire.built == {"text": "7"}


@pytest.mark.parametrize("target", [("tool", "noop"), ("session", "s-1")])
async def test_a_library_that_does_not_build_fails_no_fire_of_a_hook_without_a_program(
    make_app, target: tuple[str, str]
) -> None:
    serve_broken_library()
    app = make_app()
    kind, name = target

    await _fire(_hook(target_kind=kind, target_name=name), {"n": 7})

    assert len(app.tools.runs) + len(app.interactions.handed_over) == 1


@pytest.mark.parametrize("field", ["condition", "start_expr", "subject.key_expr"])
async def test_a_library_that_does_not_build_fails_the_fire_of_a_hook_with_a_program(make_app, field: str) -> None:
    serve_broken_library()
    app = make_app()

    with pytest.raises(JqLibraryError):
        await _fire(_hook(**_calling(field, ".n")), {"n": 7})
    assert app.tools.runs == []
