"""A model call that names its own address is sent no key of the deployment's, through the loop's built model."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import SecretStr
from tai42_kit.llm import models
from tai42_kit.llm.settings import LLMSettings

from tai42_skeleton.operations.model_call import prepare
from tai42_skeleton.operations.model_call.prepare import LoopFields

from ._rig import Rig, rig_bound

_DEPLOYMENT_KEY = "deployment-key"
_HOST_KEY = "host-key"
_REPLY = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": "m",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


class _KeylessServer:
    """A local chat-completions server that needs no key and records each request's headers."""

    def __init__(self) -> None:
        self.headers: list[dict[str, str]] = []
        seen = self.headers

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                return

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("content-length", 0)))
                seen.append({name.lower(): value for name, value in self.headers.items()})
                data = json.dumps(_REPLY).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.send_header("connection", "close")
                self.close_connection = True
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[_KeylessServer]:
    monkeypatch.setattr(prepare, "get_llm_async", models.get_llm_async)
    monkeypatch.setattr(prepare, "llm_settings", lambda: LLMSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY)))
    monkeypatch.setenv("OPENAI_API_KEY", _HOST_KEY)
    running = _KeylessServer()
    models._cached_llm.cache_clear()
    yield running
    models._cached_llm.cache_clear()
    running.close()


def _fields(llm_kwargs: dict[str, str]) -> LoopFields:
    return LoopFields(
        llm_provider="openai",
        llm_kwargs=llm_kwargs,
        instructions="",
        response_format=None,
        tools=None,
        presets=[],
        max_steps=1,
        system_content_kwargs=None,
    )


@pytest.mark.usefixtures("rig")
async def test_a_call_naming_an_address_and_no_key_sends_no_key_of_the_deployment(server: _KeylessServer) -> None:
    parts = await prepare.build_loop_parts(_fields({"base_url": server.url}))
    answer = await parts.llm.ainvoke("hello")
    assert answer.text == "hi"
    sent = list(server.headers[0].values())
    assert [value for value in sent if _DEPLOYMENT_KEY in value or _HOST_KEY in value] == []


@pytest.mark.usefixtures("rig")
async def test_a_callers_own_key_reaches_its_address(server: _KeylessServer) -> None:
    parts = await prepare.build_loop_parts(_fields({"base_url": server.url, "api_key": "caller-key"}))
    await parts.llm.ainvoke("hello")
    assert server.headers[0]["authorization"] == "Bearer caller-key"
