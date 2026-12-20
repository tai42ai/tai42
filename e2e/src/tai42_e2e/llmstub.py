"""A scripted, deterministic model server, on the OpenAI chat-completions wire and the Anthropic Messages wire.

Monkeypatching the LLM cannot cross a process boundary, so the seam moves to
where production configures it: the SUT builds ``ChatOpenAI`` from
``LLM_BASE_URL`` / ``LLM_API_KEY`` / ``LLM_MODEL``, and Claude Code reads
``ANTHROPIC_BASE_URL``, which a stack points at this server. Turns are enqueued
ahead of time via ``POST /_script``, one queue for both wires; an empty queue
on arrival is a loud 500, never a silent default reply, so an unscripted call
fails the test."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from tai42_e2e._threaded import ThreadedServer
from tai42_e2e.ports import allocate_port

#: The message of the service's authentication error :meth:`LlmStub.refuse_authentication` answers with.
AUTHENTICATION_REFUSAL = "invalid authentication credentials"


class LlmStub:
    """A threaded scripted LLM. Script a list of turns, each either
    ``{"content": str}`` (a final assistant message),
    ``{"tool_call": {"name", "arguments"}}`` (a single tool call) or
    ``{"tool_calls": [{"name", "arguments"}, ...]}`` (several tool calls in one
    model step, run in parallel by the agent). Reset the queue between agent tests.
    On the chat-completions wire a turn may add ``"usage": {"input_tokens",
    "output_tokens"}``, the figures its reply reports (each ``0`` where unset), or
    ``"usage": None``, a reply that reports none; a streamed reply reports its figures in a
    last chunk where the call asks for them (``stream_options.include_usage``), as the
    service does. A turn ``{"refusal": {"status", "type", "message"}}`` is the service's
    error answer on either wire.

    ``POST /v1/messages`` serves the same queue on the Anthropic Messages wire, streamed
    as SSE where the call asks for a stream, else whole (:attr:`root_url` is the
    ``ANTHROPIC_BASE_URL``). Claude Code's call that names a new session, which
    runs beside the session's first turn, is answered with a fixed title and takes no
    turn of the queue. There a turn may add ``"usage": {"input_tokens",
    "output_tokens"}``, the figures its reply reports, each ``0`` where unset, and
    ``"thinking": str``, the text of a thinking block sent before what it answers; a
    turn ``{"refusal": {"status", "type", "message"}}`` is the service's error answer:
    that HTTP status, with an error body of that type and message. :meth:`refuse_authentication` answers every
    Messages call as the service refuses a credential it does not accept, until reset.
    :meth:`hold` keeps each scripted Messages reply unsent until :meth:`release`; a refusal, an
    error answer and the naming call are answered at once. :meth:`script_agent`
    keeps a queue of its own for the Messages calls of one subagent, told apart by the prompt it
    was given, so its calls and the main thread's, in flight at once, each take their own turns.

    It also serves ``/v1/embeddings`` with DETERMINISTIC vectors (a fixed-length
    hash of each input item), so the vector-store agents (retrieval) embed and
    search entirely offline. Embedding calls are NOT scripted — they answer any
    body — so they never consume a chat turn.

    It also serves ``/v1/systemone`` with DETERMINISTIC classification answers
    (each answer hashed from the request's ``state`` and the question), so the
    classify tool runs offline and a ``state`` dropped or corrupted on the wire
    shows up as a different answer. The classifier vendor points at
    :attr:`root_url` (no ``/v1``) and appends ``/v1/systemone`` itself. These
    calls are NOT scripted either; :meth:`override_classifier_answer` replaces
    one named question's answer, for a leg that needs an answer the hash would
    never give (one outside a set its request declares)."""

    # The fixed embedding dimensionality the stub reports; small but nonzero so a
    # store index has a stable width across put + query + the dims probe.
    _EMBEDDING_DIMS = 16

    def __init__(self, host: str = "127.0.0.1", port: int | None = None) -> None:
        self.host = host
        # A caller may pin the port (the browser-e2e runner does, so a Playwright
        # spec can script the stub over HTTP at a known origin); otherwise take an
        # ephemeral one.
        self.port = port if port is not None else allocate_port()
        self._queue: deque[dict[str, Any]] = deque()
        # The turns of each subagent's Messages calls, by the prompt that began it.
        self._agent_queues: dict[str, deque[dict[str, Any]]] = {}
        self._requests: list[dict[str, Any]] = []
        # The Messages calls that took a turn of the queue, in their order.
        self._message_turns: list[dict[str, Any]] = []
        # When set, a completion carrying a FORCED ``tool_choice`` is answered with the
        # vendor's 400 instead of a scripted turn — the refusing-model leg that proves the
        # native structured-output plan sends no forced choice.
        self._refuse_forced_tool_choice = False
        # When set, every Messages call is answered with the service's authentication error and takes no turn.
        self._refuse_authentication = False
        # Per-completion delay and in-flight high-water mark for observing turn concurrency.
        # Mutated only on the stub's single-threaded serving loop, so no lock is needed.
        self._response_delay_seconds = 0.0
        self._in_flight_completions = 0
        self._max_in_flight_completions = 0
        # Vendor answers that replace the hashed answer of the named classification
        # question, until reset.
        self._classifier_overrides: dict[str, dict[str, Any]] = {}
        # Set while no Messages reply is held; each waits for it on a thread of its own.
        self._released = threading.Event()
        self._released.set()
        self._held_replies = 0
        self._held_lock = threading.Lock()
        self._server = ThreadedServer(self._build_app(), host, self.port)

    @property
    def base_url(self) -> str:
        """The ``LLM_BASE_URL`` an agent stack points at (OpenAI ``/v1`` root)."""
        return f"http://{self.host}:{self.port}/v1"

    @property
    def root_url(self) -> str:
        """The stub's site root (no ``/v1`` path); the classifier vendor appends
        ``/v1/systemone`` beneath it itself."""
        return f"http://{self.host}:{self.port}"

    def start(self) -> None:
        self._server.start()

    def stop(self) -> None:
        self._server.stop()

    def script(self, turns: list[dict[str, Any]]) -> None:
        """Replace the pending turn queue."""
        self._queue = deque(turns)

    def script_agent(self, prompt: str, turns: list[dict[str, Any]]) -> None:
        """Replace the pending turns of the Messages calls whose first message is the text ``prompt``: a subagent's,
        begun with that prompt."""
        self._agent_queues[prompt] = deque(turns)

    def reset(self) -> None:
        self.release()
        self._queue.clear()
        self._agent_queues.clear()
        self._requests.clear()
        self._message_turns.clear()
        self._response_delay_seconds = 0.0
        self._in_flight_completions = 0
        self._max_in_flight_completions = 0
        self._refuse_forced_tool_choice = False
        self._refuse_authentication = False
        self._classifier_overrides.clear()

    def hold(self) -> None:
        """Keep each scripted Messages reply unsent, its request recorded, until :meth:`release`; a refusal,
        an error answer and the naming call are answered at once."""
        self._released.clear()

    def release(self) -> None:
        """Send every held Messages reply, and hold none from now on."""
        self._released.set()

    @property
    def held_replies(self) -> int:
        """How many Messages replies wait for :meth:`release` now."""
        with self._held_lock:
            return self._held_replies

    def override_classifier_answer(self, name: str, answer: dict[str, Any]) -> None:
        """Answer the classification question ``name`` with ``answer`` (a vendor answer
        body) instead of its hashed answer, on every ``/v1/systemone`` call until reset."""
        self._classifier_overrides[name] = answer

    def refuse_forced_tool_choice(self) -> None:
        """Answer the vendor's 400 to any completion that binds a forced ``tool_choice``.

        A structured-output run that still succeeds with this on proves no forced choice
        reached the wire (the native plan), reproducing a refusing model's behaviour.
        """
        self._refuse_forced_tool_choice = True

    def refuse_authentication(self) -> None:
        """Answer every Messages call, a retry and the session's naming among them, with the service's ``401``
        ``authentication_error``, as for a credential it does not accept; no call takes a turn."""
        self._refuse_authentication = True

    @property
    def requests(self) -> list[dict[str, Any]]:
        """The recorded request bodies, for asserting what the agent sent."""
        return list(self._requests)

    @property
    def message_turns(self) -> list[dict[str, Any]]:
        """The bodies of the Messages calls that took a turn of the queue, in their order."""
        return list(self._message_turns)

    def set_response_delay(self, seconds: float) -> None:
        """Hold every chat completion open for ``seconds`` before answering, so concurrent
        turns overlap long enough for :attr:`max_in_flight_completions` to see the peak."""
        self._response_delay_seconds = seconds

    @property
    def max_in_flight_completions(self) -> int:
        """The most chat completions ever in flight at once since the last reset — the peak
        concurrent turns, as the turn engine's global ceiling bounds it."""
        return self._max_in_flight_completions

    def _next_turn(self, queue: deque[dict[str, Any]] | None = None) -> dict[str, Any]:
        queue = self._queue if queue is None else queue
        if not queue:
            raise _UnscriptedError()
        return queue.popleft()

    def _queue_of(self, body: dict[str, Any]) -> deque[dict[str, Any]]:
        """The queue a Messages call takes its turn from: its subagent's, where its first message began one."""
        messages = body.get("messages") or [{}]
        first = messages[0].get("content")
        texts = [first] if isinstance(first, str) else [block.get("text") for block in first or []]
        for prompt, queue in self._agent_queues.items():
            if prompt in texts:
                return queue
        return self._queue

    async def _serve_completion(self, body: dict[str, Any]) -> Any:
        """Serve one scripted chat-completion turn (streaming or whole), tracking
        in-flight concurrency and refusing loudly when the script queue is empty."""
        self._in_flight_completions += 1
        self._max_in_flight_completions = max(self._max_in_flight_completions, self._in_flight_completions)
        try:
            self._requests.append(body)
            choice = body.get("tool_choice")
            if self._refuse_forced_tool_choice and choice not in (None, "auto", "none"):
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": {"message": 'tool_choice: type "tool" and "any" are not supported for this model.'}
                    },
                )
            try:
                turn = self._next_turn()
            except _UnscriptedError:
                return JSONResponse(
                    status_code=500,
                    content={"error": {"message": "llmstub: no scripted turn for this call"}},
                )
            if "refusal" in turn:
                refusal = turn["refusal"]
                return JSONResponse(
                    status_code=refusal["status"],
                    content={"error": {"type": refusal["type"], "message": refusal["message"], "code": None}},
                )
            if self._response_delay_seconds > 0:
                # Server-side response latency, not a client poll — holds the completion
                # open so concurrent turns overlap.
                await asyncio.sleep(self._response_delay_seconds)  # noqa: TID251
            if body.get("stream"):
                return StreamingResponse(_stream(turn, body), media_type="text/event-stream")
            return JSONResponse(content=_completion(turn, body))
        finally:
            self._in_flight_completions -= 1

    async def _serve_messages(self, body: dict[str, Any]) -> Any:
        """Serve one scripted turn on the Messages wire; a scripted reply waits for a held stub's release."""
        self._requests.append(body)
        if self._refuse_authentication:
            return JSONResponse(
                status_code=401, content=_messages_error(AUTHENTICATION_REFUSAL, kind="authentication_error")
            )
        if _names_the_session(body):
            # Claude Code's own call beside a conversation's first turn, in flight with it: no turn of the script.
            return _messages_reply(_SESSION_TITLE, body)
        try:
            turn = self._next_turn(self._queue_of(body))
        except _UnscriptedError:
            return JSONResponse(status_code=500, content=_messages_error("llmstub: no scripted turn for this call"))
        self._message_turns.append(body)
        if "refusal" in turn:
            refusal = turn["refusal"]
            return JSONResponse(
                status_code=refusal["status"], content=_messages_error(refusal["message"], kind=refusal["type"])
            )
        if not self._released.is_set():
            with self._held_lock:
                self._held_replies += 1
            try:
                await asyncio.to_thread(self._released.wait)
            finally:
                with self._held_lock:
                    self._held_replies -= 1
        return _messages_reply(turn, body)

    def _build_app(self) -> FastAPI:
        app = FastAPI()

        @app.head("/api/hello")
        async def hello() -> Any:
            """The reachability check Claude Code makes before its first call."""
            return JSONResponse(content={})

        @app.post("/v1/messages")
        async def messages(request: Request) -> Any:
            return await self._serve_messages(await request.json())

        @app.post("/v1/chat/completions")
        async def chat_completions(request: Request) -> Any:
            return await self._serve_completion(await request.json())

        @app.post("/v1/embeddings")
        async def embeddings(request: Request) -> Any:
            """Return a deterministic vector per input item. OpenAI-compatible:
            the request ``input`` is a string or a list of strings/token-id arrays,
            and the response carries one ``embedding`` per item, in order. Identical
            input always yields the identical vector, so a store round-trip is
            reproducible offline.

            A request with no ``input`` is a malformed call, not a request for a
            default: it is refused loudly (like an unscripted completion) so a
            client that stops sending the field fails its test instead of being
            served a plausible-looking vector."""
            body = await request.json()
            raw = body.get("input")
            if raw is None or (isinstance(raw, list) and not raw):
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": {"message": f"llmstub: /v1/embeddings requires a non-empty 'input'; got {body!r}"}
                    },
                )
            items = raw if isinstance(raw, list) else [raw]
            data = [
                {"object": "embedding", "index": i, "embedding": _deterministic_vector(item)}
                for i, item in enumerate(items)
            ]
            return JSONResponse(
                content={
                    "object": "list",
                    "data": data,
                    "model": body.get("model", "e2e-embed"),
                    "usage": {"prompt_tokens": 0, "total_tokens": 0},
                }
            )

        @app.post("/v1/systemone")
        async def systemone(request: Request) -> Any:
            """Answer a TypeSafe classification request DETERMINISTICALLY, so the
            classify tool runs entirely offline. The request body carries a
            ``model``, the ``state`` under judgement, and a non-empty
            ``questions`` map; each answer is hashed from the ``state``, the
            question's name, and the question body, so an identical request always
            yields the identical answer and any change to the ``state`` on the wire
            yields a different answer. The response is a vendor
            ``ClassifierResponse`` body, and the ``x-typesafe-request-id`` header
            is what the vendor copies into ``ClassifierResponse.request_id``.

            A body with no non-empty ``questions`` map, or a question with an
            unrecognized ``type`` or missing criteria, is a malformed call refused
            loudly (a 400), never served a plausible-looking answer."""
            body = await request.json()
            questions = body.get("questions")
            if not isinstance(questions, dict) or not questions:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": {
                            "message": f"llmstub: /v1/systemone requires a non-empty 'questions' map; got {body!r}"
                        }
                    },
                )
            state = body.get("state")
            try:
                answers = {
                    name: self._classifier_overrides[name]
                    if name in self._classifier_overrides
                    else _classifier_answer(name, question, state)
                    for name, question in questions.items()
                }
            except _MalformedQuestionError as error:
                return JSONResponse(status_code=400, content={"error": {"message": f"llmstub: {error}"}})
            return JSONResponse(
                content={
                    "model": body.get("model", "e2e-classify"),
                    "answers": answers,
                    "usage": {"input_tokens": len(questions), "output_tokens": len(answers)},
                },
                headers={"x-typesafe-request-id": _classifier_request_id(body)},
            )

        self._install_control_routes(app)
        return app

    def _install_control_routes(self, app: FastAPI) -> None:
        """The out-of-process control plane: a standalone runner (the browser-e2e
        studio stack) boots this stub, and a Playwright spec in a separate Node
        process scripts it and reads its request log over these routes rather than
        through the in-process ``script``/``requests`` API the pytest suite uses."""

        @app.post("/_script")
        async def script_turns(request: Request) -> Any:
            body = await request.json()
            turns = body.get("turns")
            if not isinstance(turns, list):
                return JSONResponse(status_code=400, content={"error": {"message": 'body must be {"turns": [...]}'}})
            self.script(turns)
            return JSONResponse(content={"scripted": len(turns)})

        @app.post("/_reset")
        async def reset_state() -> Any:
            self.reset()
            return JSONResponse(content={"reset": True})

        @app.get("/_requests")
        async def recorded_requests() -> Any:
            return JSONResponse(content={"count": len(self._requests), "requests": self.requests})


class _UnscriptedError(Exception):
    """Raised when a completion arrives with an empty script queue."""


class _MalformedQuestionError(Exception):
    """Raised when a ``/v1/systemone`` question lacks a recognized ``type`` or the
    criteria that type requires."""


def _classifier_answer(name: str, question: Any, state: Any) -> dict[str, Any]:
    """A deterministic vendor answer for one classification question, hashed from
    the request's ``state``, the question's ``name``, and the question body, so an
    identical request reproduces the answer and any change to the ``state`` moves
    it. Every answer carries the ``type`` discriminator the vendor's answer models
    require, and every distribution is a valid vendor shape (probabilities in
    ``[0, 1]`` summing to 1).

    A ``noul`` answer is one hashed fraction. A ``choice`` answer hashes one weight
    per label (the label appended to the seed), normalises them to a distribution,
    and picks the argmax label with the peak probability as its confidence. A
    ``score`` answer hashes one weight per ordinal level, normalises them to a
    distribution keyed by integer level, and reports the expected level as its
    score with the peak probability as its confidence."""
    if not isinstance(question, dict):
        raise _MalformedQuestionError(f"a question must be an object; got {question!r}")
    question_type = question.get("type")
    seed = _answer_seed(state, name, question)
    if question_type == "noul":
        return {"type": "noul", "noul": _hash_fraction(seed)}
    if question_type == "choice":
        criteria = question.get("criteria")
        if not isinstance(criteria, dict) or not criteria:
            raise _MalformedQuestionError(f"a 'choice' question needs a non-empty 'criteria' map; got {question!r}")
        labels = list(criteria)
        probabilities = _normalise([_hash_fraction(f"{seed}{label}") for label in labels])
        distribution = dict(zip(labels, probabilities, strict=True))
        return {
            "type": "choice",
            "choice": max(distribution, key=distribution.__getitem__),
            "probabilities": distribution,
            "confidence": max(probabilities),
        }
    if question_type == "score":
        criteria = question.get("criteria")
        if not isinstance(criteria, list) or not criteria:
            raise _MalformedQuestionError(f"a 'score' question needs a non-empty 'criteria' list; got {question!r}")
        levels = range(len(criteria))
        probabilities = _normalise([_hash_fraction(f"{seed}{level}") for level in levels])
        return {
            "type": "score",
            "score": sum(level * probabilities[level] for level in levels),
            "legend": {level: criteria[level] for level in levels},
            "probabilities": {level: probabilities[level] for level in levels},
            "confidence": max(probabilities),
        }
    raise _MalformedQuestionError(f"a question 'type' must be 'noul', 'choice', or 'score'; got {question_type!r}")


def _answer_seed(state: Any, name: str, question: Any) -> str:
    """The hash seed for one question's answer: the request ``state``, the
    question name, and the question body, so the answer moves with any of them."""
    return json.dumps(state, sort_keys=True, default=str) + name + json.dumps(question, sort_keys=True, default=str)


def _hash_fraction(text: str) -> float:
    """A deterministic float in ``[0, 1]``: the first 8 hex digits of
    ``sha256(text)`` over ``0xFFFFFFFF``."""
    return int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF


def _normalise(weights: list[float]) -> list[float]:
    """Scale non-negative hashed weights into a probability distribution summing to
    1. A zero total (every hashed weight zero) has no distribution and raises."""
    total = sum(weights)
    if total <= 0:
        raise _MalformedQuestionError(f"hashed weights sum to {total}; no probability distribution exists")
    return [weight / total for weight in weights]


def _classifier_request_id(body: dict[str, Any]) -> str:
    """A stable id per classification body; the vendor copies the
    ``x-typesafe-request-id`` response header into ``ClassifierResponse.request_id``."""
    seed = json.dumps(body, sort_keys=True, default=str).encode("utf-8")
    return f"e2e-{hashlib.sha256(seed).hexdigest()[:16]}"


def _deterministic_vector(item: Any) -> list[float]:
    """A stable unit-norm float vector for one embedding input item.

    The item (a string, or a token-id list when the client tokenizes) is
    JSON-serialized and hashed; the digest bytes seed the vector components. The
    same item always maps to the same vector, so embed-then-search is
    reproducible without any model."""
    seed = json.dumps(item, sort_keys=True, default=str).encode("utf-8")
    digest = hashlib.sha256(seed).digest()
    dims = LlmStub._EMBEDDING_DIMS
    # Stretch the 32-byte digest to the required width deterministically.
    raw = (digest * (dims // len(digest) + 1))[:dims]
    vector = [(byte / 255.0) * 2.0 - 1.0 for byte in raw]
    norm = math.sqrt(sum(component * component for component in vector)) or 1.0
    return [component / norm for component in vector]


@dataclass(frozen=True)
class _ScriptedCall:
    """One tool call a scripted turn makes."""

    name: str
    arguments: dict[str, Any]


def _scripted_calls(turn: dict[str, Any]) -> list[_ScriptedCall] | None:
    """The tool calls a scripted turn makes, on every wire; ``None`` where it answers its ``content`` instead."""
    if "tool_call" in turn or "tool_calls" in turn:
        calls = [turn["tool_call"]] if "tool_call" in turn else list(turn["tool_calls"])
        return [_ScriptedCall(call["name"], call.get("arguments", {})) for call in calls]
    if "content" not in turn:
        raise ValueError(f"llmstub turn has neither 'content' nor 'tool_call' nor 'tool_calls': {turn!r}")
    return None


def _message(turn: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Build the assistant message + finish_reason for a scripted turn."""
    calls = _scripted_calls(turn)
    if calls is None:
        return {"role": "assistant", "content": turn["content"]}, "stop"
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": f"call_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
            }
            for call in calls
        ],
    }
    return message, "tool_calls"


def _completion_usage(turn: dict[str, Any]) -> dict[str, int] | None:
    """The usage figures a scripted turn's chat-completions reply reports, or ``None`` where it reports none."""
    if "usage" in turn and turn["usage"] is None:
        return None
    usage = turn.get("usage", {})
    prompt, completion = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


def _completion(turn: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    message, finish_reason = _message(turn)
    completion = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:8]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": body.get("model", "e2e-scripted"),
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
    }
    usage = _completion_usage(turn)
    return completion if usage is None else {**completion, "usage": usage}


def _stream(turn: dict[str, Any], body: dict[str, Any]):
    """Frame a scripted turn as OpenAI streaming SSE chunks."""
    chat_id = f"chatcmpl-{uuid.uuid4().hex[:8]}"
    model = body.get("model", "e2e-scripted")
    message, finish_reason = _message(turn)

    def chunk(delta: dict[str, Any], finish: str | None) -> str:
        payload = {
            "id": chat_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        return f"data: {json.dumps(payload)}\n\n"

    yield chunk({"role": "assistant"}, None)
    if finish_reason == "tool_calls":
        for index, call in enumerate(message["tool_calls"]):
            yield chunk(
                {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": call["id"],
                            "type": "function",
                            "function": {"name": call["function"]["name"], "arguments": call["function"]["arguments"]},
                        }
                    ]
                },
                None,
            )
    else:
        yield chunk({"content": message["content"]}, None)
    yield chunk({}, finish_reason)
    usage = _completion_usage(turn)
    if usage is not None and (body.get("stream_options") or {}).get("include_usage"):
        last = {"id": chat_id, "object": "chat.completion.chunk", "created": int(time.time()), "model": model}
        yield f"data: {json.dumps({**last, 'choices': [], 'usage': usage})}\n\n"
    yield "data: [DONE]\n\n"


#: The answer to Claude Code's call that names a session.
_SESSION_TITLE: dict[str, Any] = {"content": json.dumps({"title": "Scripted session"})}


def _names_the_session(body: dict[str, Any]) -> bool:
    """Whether a Messages call is Claude Code's naming of a session: no tools, an object of a ``title`` alone asked."""
    schema = body.get("output_config", {}).get("format", {}).get("schema", {})
    return (
        not body.get("tools")
        and schema.get("required") == ["title"]
        and list(schema.get("properties", {})) == ["title"]
    )


def _messages_error(message: str, *, kind: str = "api_error") -> dict[str, Any]:
    """An error body as the Messages API writes one, its error of type ``kind``."""
    return {"type": "error", "error": {"type": kind, "message": message}}


def _content_blocks(turn: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """The content blocks of a scripted turn on the Messages wire, and its ``stop_reason``."""
    thinking = []
    if "thinking" in turn:
        thinking = [{"type": "thinking", "thinking": turn["thinking"], "signature": uuid.uuid4().hex}]
    calls = _scripted_calls(turn)
    if calls is None:
        return [*thinking, {"type": "text", "text": turn["content"]}], "end_turn"
    blocks = [
        {"type": "tool_use", "id": f"toolu_{uuid.uuid4().hex[:24]}", "name": call.name, "input": call.arguments}
        for call in calls
    ]
    return [*thinking, *blocks], "tool_use"


def _streamed_block(block: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A content block as its stream opens it, empty, and the deltas that fill it."""
    match block["type"]:
        case "thinking":
            return {**block, "thinking": "", "signature": ""}, [
                {"type": "thinking_delta", "thinking": block["thinking"]},
                {"type": "signature_delta", "signature": block["signature"]},
            ]
        case "text":
            return {**block, "text": ""}, [{"type": "text_delta", "text": block["text"]}]
        case _:
            return {**block, "input": {}}, [{"type": "input_json_delta", "partial_json": json.dumps(block["input"])}]


def _messages_reply(turn: dict[str, Any], body: dict[str, Any]) -> Response:
    """A scripted turn as the Messages API answers the call: its stream of events where it asks for one, else whole."""
    message = _whole_message(turn, body)
    if body.get("stream"):
        return StreamingResponse(_message_events(message), media_type="text/event-stream")
    return JSONResponse(content=message)


def _whole_message(turn: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    """A scripted turn as one message of the Messages API."""
    blocks, stop_reason = _content_blocks(turn)
    usage = turn.get("usage", {})
    return {
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "role": "assistant",
        "model": body.get("model", "e2e-scripted"),
        "content": blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": usage.get("input_tokens", 0), "output_tokens": usage.get("output_tokens", 0)},
    }


def _message_events(message: dict[str, Any]) -> Iterator[str]:
    """Frame a whole message as the Messages API's stream of server-sent events."""

    def event(name: str, data: dict[str, Any]) -> str:
        return f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n"

    usage = message["usage"]
    opening = {**message, "content": [], "stop_reason": None, "usage": {**usage, "output_tokens": 0}}
    yield event("message_start", {"message": opening})
    for index, block in enumerate(message["content"]):
        opened, deltas = _streamed_block(block)
        yield event("content_block_start", {"index": index, "content_block": opened})
        for delta in deltas:
            yield event("content_block_delta", {"index": index, "delta": delta})
        yield event("content_block_stop", {"index": index})
    yield event(
        "message_delta",
        {
            "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
            "usage": {"output_tokens": usage["output_tokens"]},
        },
    )
    yield event("message_stop", {})
