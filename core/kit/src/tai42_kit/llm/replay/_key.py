"""What identifies a model call: its kind, model id, input and call keywords.

Connection, credential and generation settings configured on the model object are not part of a call;
the settings that shape an embedding model's vectors are.
A message is identified by what the model sees of it; its ``id``, ``response_metadata`` and
``usage_metadata`` differ between two runs of the same conversation and are left out, as is the random id the
library gives a content block it builds.
"""

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from langchain_core.messages import BaseMessage
from langchain_core.utils.utils import LC_AUTO_PREFIX

from tai42_kit.llm.replay._errors import ModelReplayKeyError

_OPTIONAL_MESSAGE_FIELDS = ("name", "role", "invalid_tool_calls", "tool_call_id", "status", "additional_kwargs")


def chat_projection(
    model: str, messages: Sequence[BaseMessage], stop: list[str] | None, kwargs: Mapping[str, Any]
) -> dict[str, Any]:
    """The identity of a chat call; ``kwargs`` is every keyword the call carries beside ``stop``."""
    params = dict(kwargs) if stop is None else {**kwargs, "stop": stop}
    return {"kind": "chat", "model": model, "input": [_message(message) for message in messages], "params": params}


def embedding_projection(
    model: str,
    op: Literal["documents", "query"],
    texts: list[str],
    kwargs: Mapping[str, Any],
    settings: Mapping[str, Any],
) -> dict[str, Any]:
    """The identity of an embedding call; a vendor may embed a document and a query differently.

    ``settings`` are the model's own that shape its vectors, such as their size.
    """
    return {
        "kind": "embedding",
        "model": model,
        "input": {"op": op, "texts": texts},
        "params": dict(kwargs),
        "settings": dict(settings),
    }


def classifier_projection(model: str, request: Mapping[str, Any]) -> dict[str, Any]:
    """The identity of a classifier call, from the request's JSON form."""
    return {"kind": "classifier", "model": model, "input": dict(request), "params": {}}


def key_of(projection: Mapping[str, Any]) -> str:
    """The SHA-256 of the projection's canonical JSON, in hex."""
    try:
        canonical = _canonical(projection)
    except (TypeError, ValueError) as exc:
        raise ModelReplayKeyError(
            f"a {projection['kind']} call cannot be recorded or replayed: JSON cannot render its "
            f"{_unrenderable(projection)}: {exc}"
        ) from exc
    return hashlib.sha256(canonical).hexdigest()


def _message(message: BaseMessage) -> dict[str, Any]:
    projected: dict[str, Any] = {"type": message.type, "content": _content(message.content)}
    for field in _OPTIONAL_MESSAGE_FIELDS:
        value = getattr(message, field, None)
        if value:
            projected[field] = value
    tool_calls = getattr(message, "tool_calls", None)
    if tool_calls:
        projected["tool_calls"] = [{name: call[name] for name in ("name", "args", "id")} for call in tool_calls]
    return projected


def _content(content: str | list[Any]) -> str | list[Any]:
    if isinstance(content, str):
        return content
    return [_without_random_id(block) if isinstance(block, dict) else block for block in content]


def _without_random_id(block: dict[str, Any]) -> dict[str, Any]:
    if not str(block.get("id")).startswith(LC_AUTO_PREFIX):
        return block
    return {key: value for key, value in block.items() if key != "id"}


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def _unrenderable(projection: Mapping[str, Any]) -> str:
    for part, label in (("params", "keyword"), ("settings", "setting")):
        for name, value in projection.get(part, {}).items():
            try:
                _canonical(value)
            except (TypeError, ValueError):
                return f"{label} {name!r}"
    return "input"
