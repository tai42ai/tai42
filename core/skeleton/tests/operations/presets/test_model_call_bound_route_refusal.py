"""The save and the rollback of a saved model call a route is bound to: a version whose ``tools`` name ``ask`` is
refused while the route cannot carry the question back, and the active version stays."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton import conversations as conversations_package
from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.operations import conversations as conversation_ops
from tai42_skeleton.operations import presets as preset_ops

from ...conversations.conftest import FakeManager, _api_route
from .conftest import _MANIFEST, _create

_ASK_TOOL = {"title": "interactions", "module": "tai42_skeleton.tools.builtin.interactions", "include": ["ask"]}

_LINE = (
    "preset 'p' runs model call 'model_call', which can ask its caller (its tools include 'ask') but the route "
    "declares no reply_expr and no resume_expr: a caller-ask has no reply/resume path"
)


async def _save(tools: list[str]) -> None:
    await preset_ops.save_version(
        name="p",
        fixed_kwargs={"tools": tools},
    )


async def _active() -> tuple[int, Any]:
    record = await instance.app.presets.store.get_preset("p")
    return record.active_version, (await instance.app.presets.store.get_active_body("p")).fixed_kwargs


@pytest.mark.usefixtures("access_control_off")
async def test_a_version_that_can_ask_is_refused_at_the_save_and_at_the_rollback(
    versioning_pg: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = Manifest.model_validate({**_MANIFEST, "tools": [*_MANIFEST["tools"], _ASK_TOOL]})
    async with instance.app.app_context(manifest):
        await _create("p", base_tool="model_call", fixed_kwargs={"tools": ["ask"]})
        await _save(["weather"])
        route = _api_route("chat").model_copy(update={"target_kind": "tool", "target_name": "p"})
        manager = FakeManager(route)
        monkeypatch.setattr(conversations_package, "get_conversations_manager", lambda: manager)
        monkeypatch.setattr(conversation_ops, "get_conversations_manager", lambda: manager)

        with pytest.raises(ConflictError) as saved:
            await _save(["weather", "ask"])
        assert str(saved.value) == (
            "preset 'p' cannot be saved — the new version would leave conversation route(s) unable to bind: "
            f"route 'chat', bound to preset 'p': the new version cannot bind it ({_LINE})"
        )
        assert await _active() == (2, {"tools": ["weather"]})

        with pytest.raises(ConflictError) as rolled_back:
            await preset_ops.rollback_preset(name="p", version=1)
        assert str(rolled_back.value) == (
            "preset 'p' cannot be rolled back to version 1 — that version would leave conversation route(s) "
            f"unable to bind: route 'chat', bound to preset 'p': version 1 cannot bind it ({_LINE})"
        )
        assert await _active() == (2, {"tools": ["weather"]})
