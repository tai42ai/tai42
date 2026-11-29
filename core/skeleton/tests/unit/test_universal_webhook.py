"""Webhook fire path through the hooks package: POST
/universal_webhook/{topic} parses the payload, keeps one hook run per registered hook via
``tai42_skeleton.hooks``, and each run's attempt runs the hook's tool through ``tai42_app``.
"""

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request
from tai42_contract.hooks.models import HookParams
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TOOL_EXTRA_IDEMPOTENCY_KEY

# The unit-suite conftest bound this singleton as the global ``tai42_app`` handle
# (the routers module below registers its route through the handle at import);
# entering ``app.app_context`` below re-binds the same singleton, which the
# routers/hooks chain resolves against at request time.
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app.instance import app
from tai42_skeleton.authz import execution as execution_module
from tai42_skeleton.hooks.cache import get_hooks_manager
from tai42_skeleton.hooks.runs import runtime
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.routers.hooks import universal_webhook

from .._fakes.ownership_check import set_ownership_gate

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
    monkeypatch.setattr(runtime, "on_serving_loop", lambda: True)


@pytest.fixture(autouse=True)
def _access_control_off(monkeypatch: pytest.MonkeyPatch):
    """A deployment with access control disabled: the fire still binds its hook's
    execution identity, built from the key alone with no policy store to read, and the
    dispatch seam allows — exactly the gate-off posture of every other door here."""
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=False))
    set_ownership_gate(monkeypatch, enable=False)


def _request(topic: str, body: dict) -> Request:
    payload = json.dumps(body).encode()
    sent = {"called": False}

    async def receive() -> dict[str, Any]:
        if sent["called"]:
            return {"type": "http.disconnect"}
        sent["called"] = True
        return {"type": "http.request", "body": payload, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": f"/universal_webhook/{topic}",
        "raw_path": f"/universal_webhook/{topic}".encode(),
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "path_params": {"topic": topic},
        "app": None,
    }
    return Request(scope, receive=receive)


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
                    tool="run_event_tool",
                    runs_as="k-fire",
                    runs_as_fingerprint="fp-fire",
                    start_expr=TemplatedText(content=".payload"),
                    tool_kwargs={"source": "webhook"},
                )
            )

            resp = await universal_webhook(_request("events", {"payload": {"id": 7}}))
            assert json.loads(bytes(resp.body)) == {"status": "accepted", "topic": "events"}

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

            resp = await universal_webhook(_request("nothing-registered", {"x": 1}))
            assert json.loads(bytes(resp.body)) == {"status": "accepted", "topic": "nothing-registered"}

            await runtime.drain_hook_runs()
            run_tool.assert_not_awaited()

    asyncio.run(run())


def test_malformed_body_is_rejected_with_400() -> None:
    raw = b"{not json"
    sent = {"called": False}

    async def receive() -> dict[str, Any]:
        if sent["called"]:
            return {"type": "http.disconnect"}
        sent["called"] = True
        return {"type": "http.request", "body": raw, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/universal_webhook/events",
        "raw_path": b"/universal_webhook/events",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "path_params": {"topic": "events"},
        "app": None,
    }

    async def run():
        return await universal_webhook(Request(scope, receive))

    response = asyncio.run(run())
    assert response.status_code == 400
    body = json.loads(bytes(response.body))
    assert body["status"] == "rejected"
    assert "malformed JSON body" in body["error"]
