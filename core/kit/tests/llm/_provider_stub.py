"""A local HTTP server standing in for every provider's API, and the models built through the kit against it."""

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from tai42_kit.llm import classifier, embedding, models
from tai42_kit.time_testing import poll_until_blocking

# google-genai (the google provider's client) subclasses ``aiohttp.ClientSession`` for its async
# session (``class AiohttpClientSession`` in ``google/genai/_api_client.py``), which aiohttp deprecates
# with a ``DeprecationWarning`` from that module; langchain-huggingface's ``ChatHuggingFace``
# validation imports langchain-community where it is installed, which raises its sunset
# ``DeprecationWarning``. Exactly those two warnings are ignored; every other warning stays an error.
VENDOR_IMPORT_WARNINGS = [
    pytest.mark.filterwarnings(
        "ignore:Inheritance class AiohttpClientSession from ClientSession is discouraged"
        ":DeprecationWarning:google.genai._api_client"
    ),
    pytest.mark.filterwarnings(
        "ignore:`langchain-community` is being sunset and is no longer actively maintained:DeprecationWarning"
    ),
]

_OPENAI_REPLY = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": "m",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}
_RESPONSES_REPLY = {
    "id": "resp_1",
    "object": "response",
    "created_at": 1,
    "status": "completed",
    "model": "m",
    "output": [
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "hi", "annotations": []}],
        }
    ],
    "parallel_tool_calls": True,
    "tool_choice": "auto",
    "tools": [],
    "usage": {
        "input_tokens": 1,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 1,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 2,
    },
}
_ANTHROPIC_REPLY = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "m",
    "content": [{"type": "text", "text": "hi"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 1, "output_tokens": 1},
}
_GEMINI_REPLY = {
    "candidates": [{"content": {"role": "model", "parts": [{"text": "hi"}]}, "finishReason": "STOP", "index": 0}],
    "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
}
_OPENAI_EMBEDDING_REPLY = {
    "object": "list",
    "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
    "model": "m",
    "usage": {"prompt_tokens": 1, "total_tokens": 1},
    "id": "e1",
}
_GEMINI_EMBEDDING_REPLY = {"embeddings": [{"values": [0.1, 0.2]}]}
_OLLAMA_EMBEDDING_REPLY = {"model": "m", "embeddings": [[0.1, 0.2]]}
# Every question of a classifier request is answered as a ``noul``.
_NOUL_ANSWER = {"type": "noul", "noul": 0.5}
_OLLAMA_REPLY = {
    "model": "m",
    "created_at": "2026-01-01T00:00:00Z",
    "message": {"role": "assistant", "content": "hi"},
    "done": True,
    "done_reason": "stop",
    "prompt_eval_count": 1,
    "eval_count": 1,
}


def _classifier_reply(request: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": request["model"],
        "answers": dict.fromkeys(request["questions"], _NOUL_ANSWER),
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


def _decisions_reply(request: dict[str, Any]) -> dict[str, Any]:
    """The reply of ``/decisions``: OpenAI lists its questions, Google keys them by name."""
    questions = request["questions"]
    if isinstance(questions, list):
        return {
            "model": request["model"],
            "answers": [{"name": q["name"], "type": "predicate", "probability": 0.5} for q in questions],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        }
    return {
        "answers": dict.fromkeys(questions, _NOUL_ANSWER),
        "usage": {"total_input_tokens": 1, "total_output_tokens": 1, "total_tokens": 2},
    }


@dataclass
class SeenRequest:
    """A request the stand-in received."""

    path: str
    # Every header line, in the order sent (a field sent twice shows twice).
    lines: list[tuple[str, str]]
    body: dict[str, Any] = field(default_factory=dict)

    @property
    def headers(self) -> dict[str, str]:
        """The header fields by lower-case name (the stub fixture has checked each is sent once)."""
        return {name.lower(): value for name, value in self.lines}

    def repeated_fields(self) -> list[str]:
        """The header field names sent on more than one line (HTTP names compared without letter case)."""
        names = [name.lower() for name, _ in self.lines]
        return sorted({name for name in names if names.count(name) > 1})


class ProviderStub:
    """A local HTTP server answering each provider's model endpoints and recording every request."""

    def __init__(self) -> None:
        self.requests: list[SeenRequest] = []
        stub = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                return

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("content-length", 0)))
                stub.requests.append(SeenRequest(self.path, list(self.headers.items()), json.loads(raw or b"{}")))
                ndjson = self.path.endswith("/api/chat")
                if self.path.endswith("/embeddings"):
                    reply: dict[str, Any] = _OPENAI_EMBEDDING_REPLY
                elif ":batchEmbedContents" in self.path:
                    reply = _GEMINI_EMBEDDING_REPLY
                elif self.path.endswith("/api/embed"):
                    reply = _OLLAMA_EMBEDDING_REPLY
                elif self.path.endswith("/v1/systemone"):
                    reply = _classifier_reply(json.loads(raw))
                elif self.path.endswith("/decisions"):
                    reply = _decisions_reply(json.loads(raw))
                elif self.path.endswith("/chat/completions"):
                    reply = _OPENAI_REPLY
                elif self.path.endswith("/responses"):
                    reply = _RESPONSES_REPLY
                elif self.path.endswith("/messages"):
                    reply = _ANTHROPIC_REPLY
                elif ":generateContent" in self.path:
                    reply = _GEMINI_REPLY
                else:
                    reply = _OLLAMA_REPLY
                data = (json.dumps(reply) + ("\n" if ndjson else "")).encode()
                self.send_response(200)
                self.send_header("content-type", "application/x-ndjson" if ndjson else "application/json")
                self.send_header("content-length", str(len(data)))
                # Each client closes its connection after the reply, so no test leaves a socket open.
                self.send_header("connection", "close")
                self.close_connection = True
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        poll_until_blocking(lambda: not self._thread.is_alive())


@contextmanager
def running_provider_stub() -> Iterator[ProviderStub]:
    """The running stand-in, the kit's model caches empty around it."""
    server = ProviderStub()
    models._cached_llm.cache_clear()
    embedding._cached_embedding.cache_clear()
    classifier._cached_classifier.cache_clear()
    yield server
    models._cached_llm.cache_clear()
    embedding._cached_embedding.cache_clear()
    classifier._cached_classifier.cache_clear()
    server.close()
    # A header field sent on two lines reaches a first-value server with only one of them.
    assert [(seen.path, seen.repeated_fields()) for seen in server.requests if seen.repeated_fields()] == []


# provider -> (the kwargs that point it at the stub, the credential header the stub sees)
PROVIDERS: dict[str, tuple[Any, tuple[str, str] | None]] = {
    "openai": (
        lambda url: {"base_url": f"{url}/v1", "api_key": "k"},
        ("authorization", "Bearer k"),
    ),
    "xai": (lambda url: {"xai_api_base": f"{url}/v1", "api_key": "k"}, ("authorization", "Bearer k")),
    "mistral": (
        lambda url: {"base_url": f"{url}/v1", "api_key": "k"},
        ("authorization", "Bearer k"),
    ),
    "anthropic": (lambda url: {"base_url": url, "api_key": "k"}, ("x-api-key", "k")),
    "google": (lambda url: {"base_url": url, "api_key": "k"}, ("x-goog-api-key", "k")),
    "ollama": (lambda url: {"base_url": url, "api_key": "k"}, ("authorization", "Bearer k")),
    "huggingface": (
        lambda url: {"base_url": url, "api_key": "k"},
        ("authorization", "Bearer k"),
    ),
}


# provider -> (the kwargs that point it at the stub, the credential header the stub sees)
EMBEDDING_PROVIDERS: dict[str, tuple[Any, tuple[str, str] | None]] = {
    "openai": (
        lambda url: {"base_url": f"{url}/v1", "api_key": "k"},
        ("authorization", "Bearer k"),
    ),
    "mistral": (
        lambda url: {"base_url": f"{url}/v1/", "api_key": "k"},
        ("authorization", "Bearer k"),
    ),
    "google": (lambda url: {"base_url": url, "api_key": "k"}, ("x-goog-api-key", "k")),
    "ollama": (lambda url: {"base_url": url, "api_key": "k"}, ("authorization", "Bearer k")),
    # A local sentence-transformers model: no HTTP client, so every connection setting but the hub token
    # (``api_key``, see the dedicated test) is refused.
    "huggingface": (lambda url: {}, None),
}


# provider -> (the kwargs that point it at the stub, the credential header the stub sees)
CLASSIFIER_PROVIDERS: dict[str, tuple[Any, tuple[str, str] | None]] = {
    "typesafe": (lambda url: {"base_url": url, "api_key": "k"}, ("authorization", "Bearer k")),
    "openai": (lambda url: {"base_url": f"{url}/v1", "api_key": "k"}, ("authorization", "Bearer k")),
    "google": (lambda url: {"base_url": url, "api_key": "k"}, ("x-goog-api-key", "k")),
}


def build_against(provider: str, stub: ProviderStub, **settings: Any) -> Any:
    """The chat model of ``provider`` pointed at ``stub``."""
    target, _ = PROVIDERS[provider]
    return models._build_llm(provider, model="m", **target(stub.url), **settings)
