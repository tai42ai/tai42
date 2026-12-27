"""Reduce a tool-run return (``ToolResult`` or raw value) to the JSON-able value each door expects.

Keeps ``SecretValue`` wrapped.
"""

import base64
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from enum import Enum
from types import GeneratorType
from typing import Any

from fastmcp.tools.base import ToolResult, resolve_serialize_by_alias
from fastmcp.utilities.types import Audio, File, Image
from mcp.types import ContentBlock, TextContent
from pydantic_core import PydanticSerializationError, to_json, to_jsonable_python
from tai42_contract.interactions import ParkSignal, RunEnd
from tai42_contract.secrets import SecretValue
from tai42_kit.media import MediaBlock

# The half-open UTF-16 surrogate range. A Python ``str`` may hold a code point here
# (e.g. ``"\ud83d"``); ``to_jsonable_python`` passes it through, but the final wire
# encode ``str.encode("utf-8")`` raises ``UnicodeEncodeError: surrogates not allowed``.
_SURROGATE_FLOOR = 0xD800
_SURROGATE_CEILING = 0xE000


class ToolResultEncodingError(Exception):
    """A tool's result, or the outcome it failed with, holds a place a door cannot write as JSON.

    That place is a lone UTF-16 surrogate, an object no encoder writes, a model's or dataclass's
    member its own JSON cannot write (bytes that are no text among them), a container that holds
    itself, or a container nested past the deepest answer. Carries the ``tool_name`` that
    produced it and the ``json_path`` of that place, so each door refuses loudly — naming the tool
    and the location — without ever putting the un-encodable value into the error (which would
    itself fail to encode). A standalone exception rather than an ``OperationError``: this module
    does not import ``operations``; each door answers it in its own form, in its words.
    """

    def __init__(self, tool_name: str, json_path: str) -> None:
        """Record the ``tool_name`` and the ``json_path`` of the un-encodable place."""
        super().__init__(f"tool {tool_name!r} produced a result that cannot be JSON-encoded at {json_path}")
        self.tool_name = tool_name
        self.json_path = json_path


class UnencodableLeafError(Exception):
    """Internal signal: a place of a result JSON cannot hold, carrying its JSON path.

    Raised inside the walk when a leaf (a pydantic model / dataclass holding a lone surrogate in a
    dict key it owns, or another member JSON cannot encode) fails to reduce — WITHOUT
    deep-reducing its internals — and at a container that holds itself or lies past the deepest
    answer. Never leaves ``run_value`` as itself: each reduction point catches it and re-raises it
    as the tool's :class:`ToolResultEncodingError` carrying the same path, so a bad leaf becomes
    the named refusal, never a 500.
    """

    def __init__(self, path: str = "") -> None:
        """Record the JSON ``path`` of the leaf that could not be reduced, from where the error is raised."""
        super().__init__(path)
        self.path = path

    def __str__(self) -> str:
        """The refusal, naming the path as it stands."""
        return f"result leaf at {self.path} cannot be JSON-encoded"

    def lies_under(self, parent: str) -> None:
        """Put ``parent``, the path of the container the path starts in, in front of it."""
        self.path = f"{parent}{self.path}"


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


def find_unencodable_place(value: Any, path: str = "$") -> str | None:
    """The JSON path of the first place of ``value`` a door cannot write, else ``None``.

    Such a place is a ``str`` KEY or leaf holding a lone UTF-16 surrogate, or a container nested past the
    deepest answer, which one of a value that holds itself always is.

    Decided by one compiled encode first: ``pydantic_core``'s ``to_json`` visits every key, value and
    item the walk below visits (``SecretValue`` revealed through ``fallback``), ``value`` as deep as the
    deepest door puts it, and refuses any string holding a surrogate and any container past its bound, so
    an encode that succeeds proves the walk would answer ``None``. Any refusal (one of these, or an
    unknown type) runs the walk, whose answer is the result.
    """
    try:
        to_json([[[value]]], fallback=_reveal_for_encode_check)
    except PydanticSerializationError:
        return _walk_unencodable_place(value, path, 0)
    return None


def _reveal_for_encode_check(obj: Any) -> Any:
    """:func:`find_unencodable_place`'s ``to_json`` ``fallback``: reveals a ``SecretValue``, refuses anything else."""
    if isinstance(obj, SecretValue):
        return obj.reveal()
    raise TypeError(f"{type(obj).__name__} is not encoded by this check")


def _walk_unencodable_place(value: Any, path: str, depth: int) -> str | None:
    """The JSON path of the first place of ``value`` a door cannot write, else ``None``; ``depth`` containers hold it.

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
    names the offending FIELD, never the value, and is itself safely encodable. A container that
    holds anything past the deepest answer is flagged at its own path, so the walk ends on a value
    that holds itself. Any other leaf is JSON-native and cannot hold a surrogate, so it returns ``None``.
    """
    if isinstance(value, SecretValue):
        return _walk_unencodable_place(value.reveal(), path, depth)
    if isinstance(value, str):
        return path if _holds_lone_surrogate(value) else None
    if not isinstance(value, (dict, list, tuple)):
        return None
    if value and depth == _DEEPEST_ANSWER:
        return path
    if isinstance(value, dict):
        entries = ((_child_path(path, key), key, item) for key, item in value.items())
    else:
        entries = ((f"{path}[{index}]", None, item) for index, item in enumerate(value))
    for place, key, item in entries:
        # A str KEY holding a surrogate is itself un-encodable; it is named ASCII-safely
        # (``_child_path``) so the path never carries the offending code point. A non-str
        # key is coerced to a clean string by the JSON encoder and can hold no surrogate.
        if isinstance(key, str) and _holds_lone_surrogate(key):
            return place
        hit = _walk_unencodable_place(item, place, depth + 1)
        if hit is not None:
            return hit
    return None


def tool_result_structured_value(result: ToolResult) -> Any:
    """The value ``result``'s structured content holds: its ``result`` where FastMCP marked the wrap.

    For a non-object return FastMCP WRAPS the structured content as ``{"result": <value>}`` and
    flags the wrap on ``_meta.fastmcp.wrap_result``; the value is then the wrapped one. ``None``
    where ``result`` has no structured content. The value is the ``ToolResult``'s own object, not a
    copy: JSON-native as ``ToolResult.__init__`` made it, and a result changed after that is handed as it stands.
    """
    structured = result.structured_content
    meta = result.meta or {}
    if isinstance(structured, dict) and meta.get("fastmcp", {}).get("wrap_result"):
        return structured["result"]
    return structured


def _tool_result_value(result: ToolResult, path: str = "$") -> Any:
    """Reduce a ``ToolResult`` to the same raw, JSON-able value the callable run path returns.

    A ``ToolResult`` is a transformed tool's ``run`` output, or a tool body's own return. Its
    structured value (:func:`tool_result_structured_value`) where it has structured content, so a
    scalar/string preset returns its bare value, exactly as a direct call of the base tool would.
    With no structured content, its content blocks in their order, each text block as its string and
    every other block as its JSON wire dict: the list of them, or the value itself of a lone block.
    Only an empty result reduces to ``None``. An error result (a mounted connector's failed call
    keeps ``is_error``) reduces to its whole MCP result envelope, flag included, the value a direct
    call of that base returns. A block the encoder cannot render raises :class:`UnencodableLeafError`
    at its place in that value, from ``path``.
    """
    if result.is_error:
        return serialize_tool_result(result.to_mcp_result(), path)
    if result.structured_content is not None:
        return tool_result_structured_value(result)
    alone = len(result.content) == 1
    values = [
        block.text
        if isinstance(block, TextContent)
        else _jsonable_keeping_secrets(block, path if alone else f"{path}[{index}]", by_alias=True)
        for index, block in enumerate(result.content)
    ]
    if not values:
        return None
    return values[0] if alone else values


def _media_as_content(value: Any) -> Any:
    """``value``'s MCP content block where it is a fastmcp media object, else ``value`` itself."""
    if isinstance(value, Image):
        return value.to_image_content()
    if isinstance(value, Audio):
        return value.to_audio_content()
    if isinstance(value, File):
        return value.to_resource_content()
    return value


def _media_or_refuse(value: Any) -> Any:
    """The encoder's fallback: the JSON of a media object's content block; any other unknown type is refused."""
    content = _media_as_content(value)
    if content is value:
        raise PydanticSerializationError(f"Unable to serialize unknown type: {type(value)}")
    return to_jsonable_python(content)


def _jsonable(value: Any, *, by_alias: bool) -> Any:
    """``value`` as the encoder renders it, a media object at any depth as its content block's JSON."""
    return to_jsonable_python(value, fallback=_media_or_refuse, by_alias=by_alias)


def _base64(raw: bytes | bytearray) -> str:
    """``raw`` as its standard base64 (RFC 4648 § 4)."""
    return base64.b64encode(raw).decode("ascii")


# The deepest value a tool answers or fails with, in containers: the encoder writes 254 inside one another, and a door
# puts the value inside at most three of its own.
_DEEPEST_ANSWER = 251

# The types whose value is its own JSON.
_JSON_SCALARS = frozenset({str, int, float, bool, type(None)})


def _json_key(key: Any, *, by_alias: bool) -> str:
    """A mapping's ``key`` as the JSON object's; a text is kept as it is, a lone surrogate in it included."""
    if type(key) is str:
        return key
    if isinstance(key, bytes) and not isinstance(key, Enum):
        return _base64(key)
    try:
        return next(iter(_jsonable({key: None}, by_alias=by_alias)))
    except (PydanticSerializationError, TypeError, UnicodeError) as exc:
        raise UnencodableLeafError(_child_path("", key)) from exc


def _jsonable_keeping_secrets(value: Any, path: str, *, by_alias: bool) -> Any:
    """JSON-normalize ``value``, a ``SecretValue`` kept wrapped round its content's JSON, a refused leaf named by path.

    The shared in-process seam keeps the wrapper so each door decides: the sync run-tool door reveals it, the
    tool-run recorder masks it. The walk descends a dict, a list, a tuple, a set, a deque and a generator, and
    writes bytes itself, since the encoder writes them as text. A lone surrogate in a key or a value of what it
    descends is PRESERVED rather than dropped or escaped — so the shared detector at the seam names it and each door
    refuses loudly. Any other leaf — an enum member, a pydantic model or a dataclass among them, written whole by
    the encoder in its own JSON — that the encoder cannot render (a lone surrogate in a dict key it owns, bytes that
    are no text, another unserializable member) raises :class:`UnencodableLeafError` carrying that leaf's path from
    ``path`` (WITHOUT deep-reducing the leaf), so the reduction point names it as the tool's un-encodable output
    rather than the walk failing anonymously into a 500. A container that holds itself, and one past the deepest
    answer, raise it too, at their path. A model's fields are named by its aliases where ``by_alias``.
    """
    try:
        return _walk(value, by_alias, set())
    except UnencodableLeafError as refusal:
        refusal.lies_under(path)
        raise


def _walk_container(value: Any, by_alias: bool, on_path: set[int]) -> Any:
    """``value``, a container :func:`_walk` descends, with each of its items walked."""
    if isinstance(value, dict):
        walked = {}
        for key, item in value.items():
            name = _json_key(key, by_alias=by_alias)
            try:
                walked[name] = _walk(item, by_alias, on_path)
            except UnencodableLeafError as refusal:
                refusal.lies_under(_child_path("", name))
                raise
        return walked
    items = []
    for index, item in enumerate(value):
        try:
            items.append(_walk(item, by_alias, on_path))
        except UnencodableLeafError as refusal:
            refusal.lies_under(f"[{index}]")
            raise
    return items


def _walk(value: Any, by_alias: bool, on_path: set[int]) -> Any:
    """``value`` walked as :func:`_jsonable_keeping_secrets` says; ``on_path`` holds its enclosing containers' ids."""
    if type(value) in _JSON_SCALARS:
        return value
    if isinstance(value, SecretValue):
        # The wrapper says who may read the content, not what its JSON is; it is no level of the value.
        return SecretValue(_walk(value.reveal(), by_alias, on_path))
    if isinstance(value, Enum):
        return _leaf(value, by_alias, len(on_path))
    if isinstance(value, (dict, list, tuple, set, frozenset, deque, GeneratorType)):
        if id(value) in on_path or len(on_path) >= _DEEPEST_ANSWER:
            raise UnencodableLeafError
        on_path.add(id(value))
        try:
            return _walk_container(value, by_alias, on_path)
        finally:
            on_path.discard(id(value))
    if isinstance(value, (bytes, bytearray)):
        return _base64(value)
    return _leaf(value, by_alias, len(on_path))


def _leaf(value: Any, by_alias: bool, depth: int) -> Any:
    """``value`` written whole by the encoder.

    The encoder counts its depth bound from what it is handed: ``value`` goes to it as deep as it sits.
    """
    for _ in range(depth):
        value = [value]
    try:
        reduced = _jsonable(value, by_alias=by_alias)
    except (PydanticSerializationError, TypeError, ValueError) as exc:
        raise UnencodableLeafError from exc
    for _ in range(depth):
        reduced = reduced[0]
    return reduced


def serialize_tool_result(result: Any, path: str = "$") -> Any:
    """Reduce a direct tool-run return to a JSON-native value.

    A live fastmcp media object (``Image`` / ``Audio`` / ``File``), wherever it sits, is its MCP content's
    JSON at its place: ``Image`` / ``Audio`` the media wire dict ``{"type": "image"|"audio", "data": <b64>,
    "mimeType": <mime>}``; a ``File`` an ``EmbeddedResource`` (``{"type": "resource", ...}``) — JSON-native,
    but NOT the media wire shape, so the direct-run UI renders it as JSON rather than as media. Bytes are
    their base64, those of an enum member, a model or a dataclass as its own JSON writes them. Any other
    result serializes via ``to_jsonable_python``.

    A returned ``ToolResult`` reduces as a transformed run's does (:func:`_tool_result_value`).

    A ``SecretValue`` is deliberately not JSON-serializable, so a result carrying one keeps the wrapper
    through the seam (revealed at the sync door, masked by the recorder). A lone surrogate (key or value) is
    likewise kept walkable rather than raising here, so the seam's detector names it; every other
    unserializable type, a cycle and a value nested past the deepest answer still raise loudly.
    ``path`` is ``result``'s place in the whole return, the root of a path the walk names.
    """
    if isinstance(result, ParkSignal):
        # An async ask parks the caller and returns a ``SuspendedInteraction`` sentinel; a resume
        # that leaves questions its run waits on open, its own or a nested run's, returns a
        # ``ResumeBuffered``, and one whose end is another's to deliver a ``ResumeHandedOff``.
        # Each is a non-terminal park signal: keep the object through the direct-run seam (never
        # flattened to a plain dict) so the delivery chokepoint and the turn engine recognize the
        # still-parked run by TYPE rather than mistaking it for a terminal result. Each edge door
        # that serializes for the wire does so at its own boundary.
        return result
    if isinstance(result, RunEnd):
        # The platform reads whose end this is by type; only the output it holds is reduced.
        output = serialize_tool_result(result.result, _child_path(path, "result"))
        return RunEnd(run_delivery_id=result.run_delivery_id, result=output)
    if isinstance(result, ToolResult):
        return _tool_result_value(result, path)
    return _jsonable_keeping_secrets(result, path, by_alias=resolve_serialize_by_alias(result))


@contextmanager
def naming_unencodable_leaf(tool_name: str) -> Iterator[None]:
    """Re-raise an :class:`UnencodableLeafError` raised inside as ``tool_name``'s :class:`ToolResultEncodingError`."""
    try:
        yield
    except UnencodableLeafError as exc:
        raise ToolResultEncodingError(tool_name, exc.path) from exc


def refuse_unencodable(tool_name: str, value: Any) -> None:
    """Refuse a reduced run value a door cannot write: a lone UTF-16 surrogate it kept walkable, or too deep a nesting.

    Raises the :class:`ToolResultEncodingError` naming ``tool_name`` and the path. A park signal is a
    marker object, never a wire result, and is not checked.
    """
    if isinstance(value, ParkSignal):
        return
    path = "$"
    if isinstance(value, RunEnd):
        value, path = value.result, _child_path(path, "result")
    offending_path = find_unencodable_place(value, path)
    if offending_path is not None:
        raise ToolResultEncodingError(tool_name, offending_path)


def tool_run_value(tool_name: str, result: Any) -> Any:
    """The value ``run_tool`` returns for ``tool_name`` when its callable body's return is ``result``.

    ``result`` reduced by :func:`serialize_tool_result`, refused with the
    :class:`ToolResultEncodingError` naming ``tool_name`` and the path when a door cannot write it: a leaf
    the reduction cannot render, a lone surrogate, or a container past the deepest answer
    (:func:`refuse_unencodable`).
    """
    with naming_unencodable_leaf(tool_name):
        value = serialize_tool_result(result)
    refuse_unencodable(tool_name, value)
    return value


def _is_block(value: Any) -> bool:
    """Whether ``value`` is a content block, or a media object a tool's conversion makes one of."""
    return isinstance(value, ContentBlock | MediaBlock)


def content_form(returned: Any, value: Any) -> Any:
    """What a tool's conversion makes MCP content of: ``value``, the run's value of a body's return ``returned``.

    Each content block the body returned, alone or as an item of a list or tuple, stands as the block it is in place of
    its JSON.
    """
    if _is_block(returned):
        return returned
    if isinstance(returned, (list, tuple)) and any(_is_block(item) for item in returned):
        return [item if _is_block(item) else reduced for item, reduced in zip(returned, value, strict=True)]
    return value
