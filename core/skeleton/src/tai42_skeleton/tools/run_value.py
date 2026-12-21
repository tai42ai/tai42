"""Reduce a tool-run return (``ToolResult`` or raw value) to the JSON-able value each door expects.

Keeps ``SecretValue`` wrapped.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import orjson
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.types import Audio, File, Image
from mcp.types import TextContent
from pydantic_core import PydanticSerializationError, to_jsonable_python
from tai42_contract.interactions import ResumeBuffered, RunEnd, SuspendedInteraction
from tai42_contract.secrets import SecretValue
from tai42_kit.media import MediaBlock

# The half-open UTF-16 surrogate range. A Python ``str`` may hold a code point here
# (e.g. ``"\ud83d"``); ``to_jsonable_python`` passes it through, but the final wire
# encode ``str.encode("utf-8")`` raises ``UnicodeEncodeError: surrogates not allowed``.
_SURROGATE_FLOOR = 0xD800
_SURROGATE_CEILING = 0xE000


class ToolResultEncodingError(Exception):
    """A tool's reduced result holds a lone UTF-16 surrogate no JSON encoder can render.

    Carries the ``tool_name`` that produced it and the ``json_path`` of the offending
    string leaf, so each door refuses loudly — naming the tool and the location — without
    ever putting the un-encodable value into the error (which would itself fail to encode).
    A standalone exception rather than an ``OperationError``: this module
    does not import ``operations``; each door maps it to its own edge error.
    """

    def __init__(self, tool_name: str, json_path: str) -> None:
        """Record the ``tool_name`` and the ``json_path`` of the un-encodable string leaf."""
        super().__init__(f"tool {tool_name!r} produced a result that cannot be JSON-encoded at {json_path}")
        self.tool_name = tool_name
        self.json_path = json_path


class UnencodableLeafError(Exception):
    """Internal signal: a leaf ``to_jsonable_python`` cannot render, carrying the leaf's JSON path.

    Raised inside the fallback walk when a leaf (a pydantic model / dataclass holding a lone
    surrogate in a dict key it owns, or another member JSON cannot encode) fails to reduce —
    WITHOUT deep-reducing its internals. Never leaves ``run_value`` as itself: each reduction
    point catches it and re-raises the door-appropriate named error (``ToolResultEncodingError``
    / edge error) carrying the same path, so a bad leaf becomes the named refusal, never a 500.
    """

    def __init__(self, path: str) -> None:
        """Record the JSON ``path`` of the leaf that could not be reduced."""
        super().__init__(f"result leaf at {path} cannot be JSON-encoded")
        self.path = path


def _holds_lone_surrogate(text: str) -> bool:
    """Whether ``text`` holds a code point in the UTF-16 surrogate range (first hit short-circuits)."""
    return any(_SURROGATE_FLOOR <= ord(char) < _SURROGATE_CEILING for char in text)


def _child_path(path: str, key: Any) -> str:
    """The path segment for a dict ``key``, ASCII-safe: a surrogate-bearing key is escaped via ``!a``.

    A surrogate in a key can never appear raw in a path (the path is itself JSON-encoded in the
    error), so it is escaped; a clean key (or a non-str key the JSON encoder coerces) appears
    verbatim.
    """
    if isinstance(key, str) and _holds_lone_surrogate(key):
        return f"{path}.{key!a}"
    return f"{path}.{key}"


def find_lone_surrogate(value: Any, path: str = "$") -> str | None:
    """The JSON path of the first ``str`` KEY or leaf holding a lone UTF-16 surrogate, else ``None``.

    Decided by one C encode first: ``orjson`` visits every key, value and item the walk below
    visits (``SecretValue`` revealed through ``default``) and refuses any string holding a
    surrogate, so an encode that succeeds proves the walk would answer ``None``. Any refusal (a
    surrogate, or anything else orjson does not encode: an integer beyond 64 bits, a non-``str``
    key, deep nesting, an unknown type) runs the walk, whose answer is the result.
    """
    try:
        orjson.dumps(value, default=_reveal_for_encode_check)
    except TypeError:
        return _walk_lone_surrogate(value, path)
    return None


def _reveal_for_encode_check(obj: Any) -> Any:
    """The ``orjson`` ``default`` of :func:`find_lone_surrogate`: reveals a ``SecretValue``, refuses anything else."""
    if isinstance(obj, SecretValue):
        return obj.reveal()
    raise TypeError(f"{type(obj).__name__} is not encoded by the surrogate check")


def _walk_lone_surrogate(value: Any, path: str) -> str | None:
    """The JSON path of the first ``str`` KEY or leaf holding a lone UTF-16 surrogate, else ``None``.

    A single bounded DFS over a reduced JSON-native ``value`` in the same order the
    ``json.dumps`` that follows would visit it — a dict recurses each entry KEY then value
    (``path`` gains ``.<key>``), a list/tuple recurses by index (``path`` gains ``[<i>]``), a
    ``str`` leaf is scanned once and short-circuits on the first surrogate, and a
    ``SecretValue`` leaf is revealed and its content recursed so a surrogate a door reveals
    later (the sync door's ``unwrap_secrets`` before the wire encode) is caught by the same
    walk. A dict KEY holding a surrogate is un-encodable exactly as a value is, so it is
    flagged too; it is named ASCII-safely via the ``!a`` conversion (which escapes the
    surrogate to an ASCII form) so the returned path never carries the offending code point
    into the error's OWN encoding. Every other path segment is an ancestor key or index, so the path
    names the offending FIELD, never the value, and is itself safely encodable. Any other
    leaf is JSON-native and cannot hold a surrogate, so it returns ``None``.
    """
    if isinstance(value, SecretValue):
        return _walk_lone_surrogate(value.reveal(), path)
    if isinstance(value, str):
        return path if _holds_lone_surrogate(value) else None
    if isinstance(value, dict):
        for key, item in value.items():
            # A str KEY holding a surrogate is itself un-encodable; it is named ASCII-safely
            # (``_child_path``) so the path never carries the offending code point. A non-str
            # key is coerced to a clean string by the JSON encoder and can hold no surrogate.
            if isinstance(key, str) and _holds_lone_surrogate(key):
                return _child_path(path, key)
            hit = _walk_lone_surrogate(item, _child_path(path, key))
            if hit is not None:
                return hit
        return None
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            hit = _walk_lone_surrogate(item, f"{path}[{index}]")
            if hit is not None:
                return hit
        return None
    return None


def tool_result_structured_value(result: ToolResult) -> Any:
    """The value ``result``'s structured content holds: its ``result`` where FastMCP marked the wrap.

    For a non-object return FastMCP WRAPS the structured content as ``{"result": <value>}`` and
    flags the wrap on ``_meta.fastmcp.wrap_result``; the value is then the wrapped one. ``None``
    where ``result`` has no structured content. The value is the ``ToolResult``'s own object, not a
    copy; ``ToolResult.__init__`` already reduced it with ``to_jsonable_python``, so it is JSON-native.
    """
    structured = result.structured_content
    meta = result.meta or {}
    if isinstance(structured, dict) and meta.get("fastmcp", {}).get("wrap_result"):
        return structured["result"]
    return structured


def _tool_result_value(result: ToolResult) -> Any:
    """Reduce a ``ToolResult`` to the same raw, JSON-able value the callable run path returns.

    A ``ToolResult`` is a transformed tool's ``run`` output, or a tool body's own return. Its
    structured value (:func:`tool_result_structured_value`) where it has structured content, so a
    scalar/string preset returns its bare value, exactly as a direct call of the base tool would.
    With no structured content, its content blocks in their order, each text block as its string and
    every other block as its JSON wire dict: the list of them, or the value itself of a lone block.
    Only an empty result reduces to ``None``. An error result (a mounted connector's failed call
    keeps ``is_error``) reduces to its whole MCP result envelope, flag included, the value a direct
    call of that base returns.
    """
    if result.is_error:
        return serialize_tool_result(result.to_mcp_result())
    if result.structured_content is not None:
        return tool_result_structured_value(result)
    values = [block.text if isinstance(block, TextContent) else to_jsonable_python(block) for block in result.content]
    if not values:
        return None
    return values[0] if len(values) == 1 else values


def _jsonable_keeping_secrets(value: Any, path: str = "$") -> Any:
    """JSON-normalize ``value`` but keep any ``SecretValue`` wrapped, tracking each leaf's path.

    The shared in-process seam keeps the wrapper so each door decides: the sync run-tool door
    reveals it, the tool-run recorder masks it. Recursion mirrors the ``mask``/``unwrap`` walk
    (dict/list/tuple), building the JSON ``path`` as it descends. A non-container, non-secret
    leaf ``to_jsonable_python`` cannot render — a pydantic model / dataclass holding a lone
    surrogate in a dict key it owns, or another unserializable member — raises
    :class:`UnencodableLeafError` carrying that leaf's path (WITHOUT deep-reducing the leaf), so
    the reduction point names it as the tool's un-encodable output rather than the walk failing
    anonymously into a 500.
    """
    if isinstance(value, SecretValue):
        return value
    if isinstance(value, dict):
        return {key: _jsonable_keeping_secrets(item, _child_path(path, key)) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable_keeping_secrets(item, f"{path}[{index}]") for index, item in enumerate(value)]
    try:
        return to_jsonable_python(value)
    except (PydanticSerializationError, UnicodeEncodeError) as exc:
        raise UnencodableLeafError(path) from exc


def _jsonable_or_keep_walkable(value: Any, path: str = "$") -> Any:
    """Reduce ``value`` to JSON-native, keeping a walkable structure when the encoder refuses.

    ``to_jsonable_python`` raises on a ``SecretValue`` (``PydanticSerializationError``) and on a
    lone surrogate in a dict KEY (``UnicodeEncodeError`` — unlike a surrogate in a VALUE, which it
    passes straight through). In both cases fall back to the manual walk, which keeps
    ``SecretValue`` wrapped and PRESERVES a surrogate key or value rather than dropping or
    escaping it — so the shared detector at the seam names it and each door refuses loudly rather
    than the reduction failing anonymously. A leaf the walk itself cannot render raises
    :class:`UnencodableLeafError` (carrying its path from ``path``, ``value``'s own place) for the
    reduction point to name.
    """
    try:
        return to_jsonable_python(value)
    except (PydanticSerializationError, UnicodeEncodeError):
        return _jsonable_keeping_secrets(value, path)


def _media_as_content(value: Any) -> Any:
    """``value``'s MCP content block where it is a fastmcp media object, else ``value`` itself."""
    if isinstance(value, Image):
        return value.to_image_content()
    if isinstance(value, Audio):
        return value.to_audio_content()
    if isinstance(value, File):
        return value.to_resource_content()
    return value


def serialize_tool_result(result: Any, path: str = "$") -> Any:
    """Reduce a direct tool-run return to a JSON-native value.

    A live fastmcp media object (``Image`` / ``Audio`` / ``File``) is NOT
    serializable by ``to_jsonable_python`` (it raises) — fastmcp's own
    media-to-MCP-content conversion lives only in ``Tool.run``, which the direct
    run path bypasses. Convert it to its MCP content first: ``Image`` / ``Audio``
    become the media wire dict ``{"type": "image"|"audio", "data": <b64>,
    "mimeType": <mime>}``; a ``File`` becomes an ``EmbeddedResource``
    (``{"type": "resource", ...}``) — JSON-native, but NOT the media wire shape,
    so the direct-run UI renders it as JSON rather than as media. Any other
    result serializes directly via ``to_jsonable_python``.

    A returned ``ToolResult`` reduces as a transformed run's does (:func:`_tool_result_value`).

    A ``SecretValue`` is deliberately not JSON-serializable, so a result carrying
    one keeps the wrapper through the seam (revealed at the sync door, masked by the
    recorder). A lone surrogate (key or value) is likewise kept walkable rather than
    raising here, so the seam's detector names it; every other unserializable type still
    raises loudly. ``path`` is ``result``'s place in the whole return, the root of a path the
    walk names.
    """
    if isinstance(result, (SuspendedInteraction, ResumeBuffered)):
        # An async ask parks the caller and returns a ``SuspendedInteraction`` sentinel; a resume
        # that leaves questions its run waits on open, its own or a nested run's, returns a
        # ``ResumeBuffered``.
        # Both are non-terminal park signals: keep the object through the direct-run seam (never
        # flattened to a plain dict) so the delivery chokepoint and the turn engine recognize the
        # still-parked run by TYPE rather than mistaking it for a terminal result. Each edge door
        # that serializes for the wire does so at its own boundary.
        return result
    if isinstance(result, RunEnd):
        # The platform reads whose end this is by type; only the output it holds is reduced.
        output = _return_value(result.result, _child_path(path, "result"))
        return RunEnd(run_delivery_id=result.run_delivery_id, result=output)
    if isinstance(result, ToolResult):
        return _tool_result_value(result)
    return _jsonable_or_keep_walkable(_media_as_content(result), path)


@contextmanager
def naming_unencodable_leaf(tool_name: str) -> Iterator[None]:
    """Re-raise an :class:`UnencodableLeafError` raised inside as ``tool_name``'s :class:`ToolResultEncodingError`."""
    try:
        yield
    except UnencodableLeafError as exc:
        raise ToolResultEncodingError(tool_name, exc.path) from exc


def refuse_unencodable(tool_name: str, value: Any, path: str = "$") -> None:
    """Refuse a reduced run value no JSON encoder can render: a lone UTF-16 surrogate it kept walkable.

    Raises the :class:`ToolResultEncodingError` naming ``tool_name`` and the path from ``path``,
    ``value``'s place in the whole return. A park signal is a marker object, never a wire result,
    and is not checked.
    """
    if isinstance(value, (SuspendedInteraction, ResumeBuffered)):
        return
    if isinstance(value, RunEnd):
        value, path = value.result, _child_path(path, "result")
    offending_path = find_lone_surrogate(value, path)
    if offending_path is not None:
        raise ToolResultEncodingError(tool_name, offending_path)


def tool_run_value(tool_name: str, result: Any, path: str = "$") -> Any:
    """The run value of ``result``, what ``tool_name``'s callable body returned or a part of it.

    ``result`` reduced by :func:`serialize_tool_result`, refused with the
    :class:`ToolResultEncodingError` naming ``tool_name`` and the path when no JSON encoder can
    render it: a leaf the reduction cannot render, or a lone surrogate (:func:`refuse_unencodable`).
    ``path`` is ``result``'s place in the whole return, the root of the path a refusal names.
    """
    with naming_unencodable_leaf(tool_name):
        value = serialize_tool_result(result, path)
    refuse_unencodable(tool_name, value, path)
    return value


def _holds_media_item(result: Any) -> bool:
    """Whether ``result`` is a list or tuple with a fastmcp media object as an item.

    Each distinct item type is tested once, so a long list of plain items costs one pass in C.
    """
    return isinstance(result, (list, tuple)) and any(issubclass(kind, MediaBlock) for kind in set(map(type, result)))


def _return_value(result: Any, path: str) -> Any:
    """``result``, a callable body's whole return standing at ``path``, reduced: a list holding media item by item."""
    if not _holds_media_item(result):
        return serialize_tool_result(result, path)
    return [
        _jsonable_or_keep_walkable(_media_as_content(item), f"{path}[{index}]") for index, item in enumerate(result)
    ]


def tool_return_value(tool_name: str, result: Any) -> Any:
    """The value ``run_tool`` returns for ``tool_name`` when its callable body's whole return is ``result``.

    A list or tuple holding a fastmcp media object as an item is the list of its items' values: each
    media item its MCP content block's JSON, each other item reduced as within the list, its
    ``SecretValue`` kept wrapped. Any other return is :func:`tool_run_value`'s. A media object nested
    deeper is refused with the :class:`ToolResultEncodingError` naming its path.
    """
    with naming_unencodable_leaf(tool_name):
        value = _return_value(result, "$")
    refuse_unencodable(tool_name, value)
    return value
