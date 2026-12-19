"""Webhook fire path through the hooks package: POST
/universal_webhook/{topic} parses the payload, keeps one hook run per registered hook via
``tai42_skeleton.hooks``, and each run's attempt runs the hook's tool through ``tai42_app``.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from tai42_contract.hooks.models import HookParams
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TOOL_EXTRA_IDEMPOTENCY_KEY

# The unit-suite conftest bound this singleton as the global ``tai42_app`` handle
# (the routers module below registers its route through the handle at import);
# entering ``app.app_context`` below re-binds the same singleton, which the
# routers/hooks chain resolves against at request time.
from tai42_skeleton.app import instance
from tai42_skeleton.app.instance import app
from tai42_skeleton.hooks.cache import get_hooks_manager
from tai42_skeleton.hooks.runs import runtime
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.routers.hooks import universal_webhook

from .._http_requests import json_request, raw_json_request
from .._http_responses import response_json

pytestmark = pytest.mark.usefixtures("execution_gate_off")

_MANIFEST = {}


@pytest.fixture(autouse=True)
def _in_memory_hooks(monkeypatch: pytest.MonkeyPatch):
    for var in ("HOOKS_REDIS_URL", "HOOKS_REDIS_MAX_CONNECTIONS", "HOOKS_MAX_WORKERS", "HOOKS_PREFIX"):
        monkeypatch.delenv(var, raising=False)
    get_hooks_manager.cache_clear()
    yield
    get_hooks_manager.cache_clear()


@pytest.fixture(autouse=True)
def _serving_loop(monkeypatch: pytest.MonkeyPatch):
    """Run the accepted hook runs in the test's own loop, as on the serving loop."""
    monkeypatch.setattr(instance, "on_serving_loop", lambda: True)


def test_webhook_fires_registered_hook_tool(monkeypatch: pytest.MonkeyPatch):
    async def run():
        async with app.app_context(Manifest.model_validate(_MANIFEST)):
            run_tool = AsyncMock()
            monkeypatch.setattr(app._tool_binding, "run_tool", run_tool)

            manager = get_hooks_manager()
            await manager.register(
                HookParams(
                    owner="k-fire",
                    name="on-event",
                    topic="events",
                    target_kind="tool",
                    target_name="run_event_tool",
                    runs_as="k-fire",
                    runs_as_fingerprint="fp-fire",
                    start_expr=TemplatedText(content=".payload"),
                    tool_kwargs={"source": "webhook"},
                )
            )

            resp = await universal_webhook(
                json_request(
                    "POST",
                    "/universal_webhook/events",
                    body={"payload": {"id": 7}},
                    after_body="disconnect",
                    topic="events",
                )
            )
            assert response_json(resp) == {"status": "accepted", "topic": "events"}

            await runtime.drain_hook_runs()
            run_tool.assert_awaited_once()
            assert run_tool.await_args is not None
            args, kwargs = run_tool.await_args
            assert args == ("run_event_tool", {"id": 7, "source": "webhook"})
            assert (kwargs["offload_sync"], kwargs["continues_chain"]) == (True, None)
            assert set(kwargs["extras"]) == {TOOL_EXTRA_IDEMPOTENCY_KEY}
            assert (await manager.list_hook_runs(None, 200, None)).items == ()

    asyncio.run(run())


def test_webhook_unknown_topic_accepts_and_runs_nothing(monkeypatch: pytest.MonkeyPatch):
    async def run():
        async with app.app_context(Manifest.model_validate(_MANIFEST)):
            run_tool = AsyncMock()
            monkeypatch.setattr(app._tool_binding, "run_tool", run_tool)

            resp = await universal_webhook(
                json_request(
                    "POST",
                    "/universal_webhook/nothing-registered",
                    body={"x": 1},
                    after_body="disconnect",
                    topic="nothing-registered",
                )
            )
            assert response_json(resp) == {"status": "accepted", "topic": "nothing-registered"}

            await runtime.drain_hook_runs()
            run_tool.assert_not_awaited()

    asyncio.run(run())


def test_malformed_body_is_rejected_with_400() -> None:
    request = raw_json_request(
        "POST", "/universal_webhook/events", raw=b"{not json", after_body="disconnect", topic="events"
    )

    async def run():
        return await universal_webhook(request)

    response = asyncio.run(run())
    assert response.status_code == 400
    body = response_json(response)
    assert body["status"] == "rejected"
    assert "malformed JSON body" in body["error"]
