"""The returns the ``returning`` tool gives by name, and each value the ``checks`` extension's check was given."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastmcp.tools.base import ToolResult
from fastmcp.utilities.types import Image
from mcp.types import CallToolResult, ImageContent, TextContent
from pydantic import BaseModel
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.secrets import SecretValue

CHECKED: list[Any] = []
REFUSED = {"a": "refused"}

IMAGE = Image(data=b"image-bytes", format="png")
BLOCK: ImageContent = IMAGE.to_image_content()
FAILED = [TextContent(type="text", text="quota used up")]
PARKED = SuspendedInteraction(interaction_id="i-1", expiry_at=None, resume_owner="owner")


class Sheet(BaseModel):
    """A model a tool returns."""

    a: int


RETURNED: dict[str, Callable[[], Any]] = {
    "mapping": lambda: {"a": [1]},
    "model": lambda: Sheet(a=1),
    "result_object": lambda: ToolResult(structured_content={"a": [1]}),
    "result_object_with_an_image": lambda: ToolResult(content=[BLOCK], structured_content={"a": [1]}),
    "image": lambda: IMAGE,
    "image_beside_text": lambda: [IMAGE, "t"],
    "image_in_a_mapping": lambda: {"a": IMAGE},
    "bytes": lambda: {"a": b"\xff"},
    "text_bytes": lambda: {"a": b"hi"},
    "generator_in_a_mapping": lambda: {"a": (number for number in range(2))},
    "failed_lookalike": lambda: {"isError": True},
    "secret": lambda: {"a": SecretValue("s3cr3t")},
    "failed_call": lambda: CallToolResult(content=[*FAILED], isError=True),
    "failed_result_object": lambda: ToolResult(content=[*FAILED], is_error=True),
    "parked": lambda: PARKED,
    "opaque": lambda: {"a": object()},
    "refused": lambda: REFUSED,
}
