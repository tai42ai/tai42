"""The answers the ``answer_probe`` tool gives by name, and the runs its body made."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from enum import Enum
from typing import Any, NamedTuple

import httpx
from fastmcp.exceptions import NotFoundError
from fastmcp.utilities.types import Image
from mcp.types import CallToolResult, ImageContent, TextContent
from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.doors.errors import MissingDoorContextError
from tai42_contract.interactions import RunEnd
from tai42_contract.secrets import SecretValue

RUNS: list[str] = []

IMAGE = Image(data=b"image-bytes", format="png")
BLOCK: ImageContent = IMAGE.to_image_content()
FAILED = CallToolResult(content=[TextContent(type="text", text="upstream down")], isError=True)
RATE_LIMITED = "429 of the upstream"
TIMED_OUT = "the upstream did not answer"
NO_FILE = "no-such-directory/picture.png"


class Opaque:
    """An object no JSON encoder writes."""


class Shot(BaseModel):
    """A model holding any value."""

    img: Any


@dataclass
class ShotRecord:
    """A dataclass holding any value."""

    img: Any


class Pair(NamedTuple):
    """A named tuple of two values."""

    first: Any
    second: Any


class Raw(BaseModel):
    """A model holding bytes."""

    raw: bytes


class EncodedRaw(BaseModel):
    """A model holding bytes it writes as base64."""

    model_config = ConfigDict(ser_json_bytes="base64")

    raw: bytes


class Named(BaseModel):
    """A model that writes its field by its own name, not by its alias."""

    model_config = ConfigDict(serialize_by_alias=False, validate_by_name=True)

    count: int = Field(alias="theCount")


class Spelled(bytes, Enum):
    """An enum of text bytes."""

    HI = b"hi"


async def _counting() -> AsyncIterator[int]:
    yield 1
    yield 2


def _yielding(*items: Any) -> Iterator[Any]:
    """A generator of ``items``, raising the one that is an error."""
    for item in items:
        if isinstance(item, Exception):
            raise item
        yield item


def _holding_itself(container: Any) -> Any:
    if isinstance(container, list):
        container.append(container)
    else:
        container["self"] = container
    return container


def _cycle_below() -> Any:
    inner: dict[str, Any] = {}
    inner["b"] = inner
    return {"a": inner}


def nested(levels: int) -> Any:
    """``levels`` mappings, each holding the next under ``k``, the last holding ``1``."""
    value: Any = 1
    for _ in range(levels):
        value = {"k": value}
    return value


def nested_lists(levels: int) -> Any:
    """``levels`` lists, each holding the next, the last holding ``1``."""
    value: Any = 1
    for _ in range(levels):
        value = [value]
    return value


def _around_a_model(levels: int) -> Any:
    """200 mappings around a model holding ``levels`` mappings."""
    value: Any = Shot(img=nested(levels))
    for _ in range(200):
        value = {"k": value}
    return value


def _raise(error: Exception) -> Any:
    raise error


def _rate_limited() -> Any:
    request = httpx.Request("GET", "https://upstream.example/items")
    raise httpx.HTTPStatusError(RATE_LIMITED, request=request, response=httpx.Response(429, request=request))


CASES: dict[str, Callable[[], Any]] = {
    "text": lambda: "hi",
    "text_bytes": lambda: b"hi",
    "bytes": lambda: b"\xff",
    "nested_bytes": lambda: {"raw": b"\xff", "text": [b"hi", "hi"], b"key": 1, b"\xff": 2, 3: "three"},
    "text_bytes_in_a_mapping": lambda: {"raw": b"hi"},
    "text_bytes_in_a_list": lambda: ["hi", b"hi"],
    "text_bytes_in_a_tuple": lambda: (b"hi", Pair("hi", b"hi")),
    "text_bytes_in_a_key": lambda: {b"hi": 1},
    "text_bytes_in_a_model": lambda: Raw(raw=b"hi"),
    "text_bytes_in_a_set": lambda: {b"hi"},
    "bytes_in_a_model": lambda: {"m": Raw(raw=b"\xff")},
    "bytes_in_a_set": lambda: {b"\xff"},
    "bytes_in_a_base64_model": lambda: EncodedRaw(raw=b"\xfb\xff"),
    "list_holding_itself": lambda: _holding_itself([]),
    "mapping_holding_itself": lambda: _holding_itself({}),
    "cycle_below": _cycle_below,
    "deep_251": lambda: nested(251),
    "deep_252": lambda: nested(252),
    "image": lambda: IMAGE,
    "image_in_a_mapping": lambda: {"img": IMAGE},
    "image_beside_a_mapping": lambda: [IMAGE, {"img": IMAGE}],
    "image_in_an_inner_list": lambda: [[IMAGE]],
    "image_in_a_model": lambda: Shot(img=IMAGE),
    "image_in_a_dataclass": lambda: ShotRecord(img=IMAGE),
    "image_in_a_set": lambda: {IMAGE},
    "image_beside_a_secret": lambda: [IMAGE, {"token": SecretValue("tok-x"), "img": IMAGE, "raw": b"\xff"}],
    "block_in_a_mapping": lambda: {"clip": BLOCK, "n": 1},
    "opaque": lambda: {"o": Opaque()},
    "surrogate": lambda: {"k": "a\ud83d"},
    "generator": lambda: (number for number in (1, 2)),
    "async_generator": _counting,
    "generators_inside": lambda: {"a": _yielding(b"hi", 2), "b": [_yielding(1, 2)]},
    "generator_raising_a_value_error": lambda: {"a": _yielding(1, ValueError("own"))},
    "generator_raising_a_key_error": lambda: {"a": _yielding(1, KeyError("own"))},
    "generator_raising_a_door_error": lambda: {"a": _yielding(1, MissingDoorContextError("a write"))},
    "image_with_no_file": lambda: {"img": Image(path=NO_FILE)},
    "image_generator": lambda: (item for item in (IMAGE, "t")),
    "failed": lambda: FAILED,
    "run_end": lambda: RunEnd(run_delivery_id="rd-1", result={"k": "v"}),
    "run_end_of_an_image": lambda: RunEnd(run_delivery_id="rd-1", result=IMAGE),
    "run_end_with_an_image": lambda: RunEnd(run_delivery_id="rd-1", result={"img": IMAGE}),
    "boom": lambda: _raise(RuntimeError("boom")),
    "rate_limited": _rate_limited,
    "timed_out": lambda: _raise(httpx.ReadTimeout(TIMED_OUT)),
    "not_found": lambda: _raise(NotFoundError("the page is gone")),
    "secret_text_bytes": lambda: {"s": SecretValue(b"hi")},
    "secret_bytes": lambda: {"s": SecretValue(b"\xff")},
    "secret_image": lambda: {"s": SecretValue(IMAGE)},
    "secret_plain": lambda: {"s": SecretValue("plain")},
    "secret_cycle": lambda: {"s": SecretValue(_holding_itself([]))},
    "secret_deep": lambda: {"s": SecretValue(nested(251))},
    "bytes_in_a_model_in_a_secret": lambda: {"s": SecretValue(Raw(raw=b"\xff"))},
    "door_error": lambda: _raise(MissingDoorContextError("a write")),
    "cycle_in_a_model": lambda: {"m": Shot(img=_holding_itself({}))},
    "deep_in_a_model": lambda: {"m": Shot(img=nested(300))},
    "deep_across_a_model": lambda: _around_a_model(100),
    "deep_251_across_a_model": lambda: _around_a_model(50),
    "deep_252_across_a_model": lambda: _around_a_model(51),
}
