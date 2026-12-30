"""The model call's input: the arguments its tool face takes and its route's body, each field typed.

An attachment is a media id or a served reference of one, a stored file ``{file: <resource id>}``, or an image by
its URL ``{url: <an absolute http or https URL with a host, or a data: URI of an image>}``. Its schema carries the
``x-tai42-attachment`` mark a schema form reads it by.
"""

from __future__ import annotations

from typing import Annotated, Any, Final, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    RootModel,
    StringConstraints,
    field_validator,
)
from tai42_contract.presets import PresetSpec
from tai42_contract.states import StateSubject
from tai42_contract.template import TemplatedText
from tai42_contract.tools import RetryLevel, ToolRetry
from tai42_kit.data_uri import data_uri_type, read_data_uri
from tai42_kit.llm.settings import ContextOverflowOwn, ThreadRetentionOwn

#: The key an attachment's JSON schema carries so a schema form knows the field for the attach control.
ATTACHMENT_ANNOTATION_KEY: Final = "x-tai42-attachment"

#: What a line's text names an image given in a ``data:`` URI.
INLINE_IMAGE_NAME: Final = "inline image"

NonBlank = Annotated[str, StringConstraints(strip_whitespace=False, min_length=1, pattern=r"\S")]


class StoredFile(BaseModel):
    """A stored file, read through the storage's one check."""

    model_config = ConfigDict(extra="forbid")

    file: NonBlank


class ImageUrl(BaseModel):
    """An image the model's provider reads from its URL: an absolute ``http``/``https`` URL or a ``data:`` URI."""

    model_config = ConfigDict(extra="forbid")

    url: str

    @field_validator("url")
    @classmethod
    def _image_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme in ("http", "https"):
            if not parts.hostname:
                raise ValueError("an image URL needs a host")
            return value
        if parts.scheme == "data":
            mime = data_uri_type(value) or "no type"
            if not mime.startswith("image/"):
                raise ValueError(f"a data: URI attachment must be an image, got {mime!r}")
            if not read_data_uri(value).content():
                raise ValueError("a data: URI attachment holds no picture")
            return value
        raise ValueError("an image URL is an absolute http or https URL or a data: URI of an image")


class Attachment(RootModel[NonBlank | StoredFile | ImageUrl]):
    """One attachment: a media id or a served reference of one, a stored file, or an image by its URL."""

    model_config = ConfigDict(json_schema_extra={ATTACHMENT_ANNOTATION_KEY: True})

    def name_in_text(self) -> str:
        """The name a line's text gives the attachment, an image in a ``data:`` URI having none of its own."""
        value = self.root
        if isinstance(value, StoredFile):
            return value.file
        if isinstance(value, ImageUrl):
            return value.url if data_uri_type(value.url) is None else INLINE_IMAGE_NAME
        return value


class UnseenLine(BaseModel):
    """A line of the conversation the model has not seen; its role and content are checked by the call."""

    model_config = ConfigDict(extra="forbid")

    role: str
    content: str = ""
    attachments: list[Attachment] = Field(default_factory=list)


class ModelCallInputBody(BaseModel):
    """What the model reads: its words, the files it reads and the lines it missed, oldest first."""

    model_config = ConfigDict(extra="forbid")

    text: str | TemplatedText | None = None
    attachments: list[Attachment] = Field(default_factory=list)
    unseen: list[UnseenLine] = Field(default_factory=list)


ToolsReach = list[str] | Literal["all-readable"]

StopAfterToolNames = Annotated[
    list[str] | None,
    Field(
        description="The tools or presets of this call, by name, after which the turn ends with no more words from "
        "the model; where one fails, or a tool not named here is called beside it, the model goes on."
    ),
]

StructuredOutputRetries = Annotated[
    NonNegativeInt | None,
    Field(
        description="How many times the model is asked again after an answer that does not match the response format; "
        "unset uses the installation's."
    ),
]

OwnContextOverflow = Annotated[
    ContextOverflowOwn | None,
    Field(
        title="Context Overflow",
        description="How this call shortens a long conversation; each value left unset is the installation's.",
    ),
]

OwnThreadRetention = Annotated[
    ThreadRetentionOwn | None,
    Field(
        title="Thread Retention",
        description="How long this call's thread is kept, never longer than the installation's; an unset "
        "waiting_minutes is the installation's, an unset finished_minutes the installation's but never longer than "
        "this call's own waiting.",
    ),
]


class ModelCallArguments(BaseModel):
    """The model call's arguments, as its tool face takes them; ``retry`` is for the calls of the tools it names."""

    model_config = ConfigDict(extra="forbid")

    input: ModelCallInputBody | None = None
    instructions: TemplatedText | None = None
    tools: ToolsReach | None = None
    presets: list[PresetSpec] | None = None
    retry: ToolRetry = RetryLevel.NEVER_REACHED
    stop_after_tools: StopAfterToolNames = None
    response_format: TemplatedText | dict[str, Any] | None = None
    structured_output_retries: StructuredOutputRetries = None
    llm_provider: str | None = None
    llm_kwargs: dict[str, Any] | None = None
    max_steps: PositiveInt | None = None
    context_overflow: OwnContextOverflow = None
    thread: NonBlank | None = None
    checkpoint: NonBlank | None = None
    checkpoint_provider: NonBlank | None = None
    thread_retention: OwnThreadRetention = None
    system_content_kwargs: dict[str, Any] | None = None
    user_content_kwargs: dict[str, Any] | None = None


class ModelCallRequest(ModelCallArguments):
    """The route's body: the arguments, and the subject a pause is indexed under."""

    subject: StateSubject | None = None


__all__ = [
    "ATTACHMENT_ANNOTATION_KEY",
    "Attachment",
    "ImageUrl",
    "ModelCallArguments",
    "ModelCallInputBody",
    "ModelCallRequest",
    "OwnContextOverflow",
    "OwnThreadRetention",
    "StopAfterToolNames",
    "StoredFile",
    "StructuredOutputRetries",
    "ToolsReach",
    "UnseenLine",
]
