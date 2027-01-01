"""A tool on a provider's model client, called through a proxy and directly in turn, on both event loops."""

import asyncio
import json
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, override
from unittest.mock import MagicMock

import pytest
import uvloop
from tai42_contract.app import tai42_app
from tai42_kit.llm.classifier import NoulQuestion
from tai42_kit.llm.models import get_llm_async
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.net.testing import url_guard_disabled

from tai42_toolbox.extensions.proxy import proxy
from tai42_toolbox.tools.classify import classify
from tai42_toolbox.tools.generate_embeddings import generate_embeddings

from ._proxy_support import _settings, _TunnelProxy

# ``TypeSafeClassifier`` is marked ``@beta`` by the vendor and warns on construction.
pytestmark = pytest.mark.filterwarnings("ignore::langchain_core._api.beta_decorator.LangChainBetaWarning")

_USAGE = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
_ANSWERS = {
    "/v1/embeddings": {
        "object": "list",
        "model": "m",
        "data": [{"object": "embedding", "index": 0, "embedding": [1.0, 2.0]}],
        "usage": {"prompt_tokens": 1, "total_tokens": 1},
    },
    "/v1/chat/completions": {
        "id": "x",
        "object": "chat.completion",
        "created": 1,
        "model": "m",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "hi"}}],
        "usage": _USAGE,
    },
    "/v1/systemone": {
        "model": "m",
        "answers": {"q": {"type": "noul", "noul": 0.5}},
        "usage": {"input_tokens": 1, "output_tokens": 1},
    },
}


@contextmanager
def _provider() -> Iterator[tuple[int, list[tuple[str, int]]]]:
    """A model provider on a loopback port: the port, and the address each request came from, in order."""
    callers: list[tuple[str, int]] = []

    class _Provider(BaseHTTPRequestHandler):
        # The connection stays open after an answer, for the client to use again.
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            callers.append(self.client_address)
            body = json.dumps(_ANSWERS[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format: str, *args: object) -> None:
            """Keep the test output quiet."""

    with ThreadingHTTPServer(("127.0.0.1", 0), _Provider) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server.server_address[1], callers
        server.shutdown()


async def _embed(address: str) -> Any:
    settings = {"base_url": f"{address}/v1", "api_key": "k", "model": "m"}
    return await generate_embeddings("hello", embedding_provider="openai", embedding_kwargs=settings)


async def _chat(address: str) -> Any:
    return await (await get_llm_async("openai", base_url=f"{address}/v1", api_key="k", model="m")).ainvoke("hello")


async def _classify(address: str) -> Any:
    settings = {"base_url": address, "api_key": "k", "model": "m"}
    questions: Any = {"q": NoulQuestion(instructions="Is it?")}
    # A classifier's call is recorded to the app's monitoring.
    with tai42_app.bound(SimpleNamespace(monitoring=MagicMock())):
        return await classify("hello", questions, classifier_provider="typesafe", classifier_kwargs=settings)


@pytest.fixture(params=[asyncio.new_event_loop, uvloop.new_event_loop], ids=["asyncio", "uvloop"])
def runner(request) -> Iterator[asyncio.Runner]:
    with url_guard_disabled(), asyncio.Runner(loop_factory=request.param) as runner:
        yield runner
        runner.run(release_loop_bound_resources())


@pytest.mark.parametrize("call", [_embed, _chat, _classify], ids=["embeddings", "chat", "classifier"])
@pytest.mark.parametrize(
    ("calls", "connections"),
    [
        (["a", "direct", "direct"], 2),
        (["direct", "a", "direct"], 2),
        (["a", "b", "a"], 2),
    ],
    ids=["proxied-then-plain", "plain-then-proxied", "two-proxies"],
)
def test_a_model_is_reached_by_each_calls_own_way(
    call: Callable[[str], Awaitable[Any]], calls: list[str], connections: int, runner, monkeypatch
):
    with _provider() as (port, callers), _TunnelProxy("http", port) as a, _TunnelProxy("http", port) as b:
        proxies = {"a": a, "b": b}
        _settings(monkeypatch, pool=[a.url(), b.url()])

        async def tool() -> str:
            return str(await call(f"http://127.0.0.1:{port}"))

        routed = proxy(tool, "tool", "desc")

        async def run() -> None:
            for way in calls:
                await (tool() if way == "direct" else routed(proxies=[proxies[way].url()]))

        runner.run(run())
        ways = {address: name for name, tunnel in proxies.items() for address in tunnel.exits}
        assert [ways.get(address, "direct") for address in callers] == calls
        # The calls of one way share their connection.
        assert len(set(callers)) == connections
