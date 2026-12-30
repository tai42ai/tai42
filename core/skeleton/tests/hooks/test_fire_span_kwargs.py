"""A fire's span holds the hook's kwargs and the link's override with each value the target tool marks a secret
wrapped; the tool gets the values as given."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.hooks import HookParams
from tai42_contract.secrets import SecretText, mask_secrets

from tai42_skeleton.app import instance
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.manifest import Manifest

from .._fakes.hook_runs import MarkRecorder
from .._fakes.mcp_surface import clean_server
from .._fakes.recording_monitoring import RecordingMonitoring

pytestmark = pytest.mark.usefixtures(clean_server.__name__)


@pytest.fixture
def span_metadata(recording_monitoring: RecordingMonitoring, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The metadata each update of a current span wrote, as the monitoring encodes it."""
    written: list[dict[str, Any]] = []

    def update(*, metadata: dict[str, Any] | None = None, **_: Any) -> None:
        if metadata is not None:
            written.append(mask_secrets(metadata))

    monkeypatch.setattr(recording_monitoring.writer, "update_current_span", update)
    return written


async def _fire(hook: HookParams, override: dict[str, Any]) -> None:
    await InMemoryHooksManager._run_hook(
        hook, {"event": 1}, override, door="hook", idempotency_key="run-1", mark_acted=MarkRecorder()
    )


async def test_the_kwargs_of_a_tool_s_fire(make_app, span_metadata: list[dict[str, Any]]) -> None:
    got: list[dict[str, str]] = []
    hook = HookParams(
        owner="alice",
        name="h",
        topic="t",
        target_kind="tool",
        target_name="seal",
        tool_kwargs={"name": "a", "key": "s3cr3t"},
    )
    async with instance.app.app_context(Manifest.model_validate({})):

        @instance.app.tools.tool(force=True)
        async def seal(name: str, key: SecretText, other_key: SecretText) -> None:
            """Take two values held secret."""
            got.append({"name": name, "key": key, "other_key": other_key})

        async def run_tool(name: str, tool_input: dict[str, Any], **_: Any) -> Any:
            return await (await instance.app.tools.get_tool(name)).run(tool_input)

        make_app().tools.run_tool = run_tool
        await _fire(hook, {"other_key": "t0k3n"})

    assert span_metadata[0]["tool_kwargs"] == {"name": "a", "key": "[secret]"}
    assert span_metadata[0]["tool_kwargs_override"] == {"other_key": "[secret]"}
    assert got == [{"name": "a", "key": "s3cr3t", "other_key": "t0k3n"}]


async def test_the_kwargs_of_a_fire_at_no_known_tool_are_held_as_given(
    make_app, span_metadata: list[dict[str, Any]]
) -> None:
    make_app()
    hook = HookParams(
        owner="alice", name="h", topic="t", target_kind="tool", target_name="absent", tool_kwargs={"name": "a"}
    )
    await _fire(hook, {"note": "b"})
    assert span_metadata[0]["tool_kwargs"] == {"name": "a"}
    assert span_metadata[0]["tool_kwargs_override"] == {"note": "b"}
