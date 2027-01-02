"""The form each provider's chat model is handed an image in, so that the platform fetches none.

A message holds an image by its link, as a ``data:`` URI or as base64. Where a provider's own chat model would
download a link, refuse a form its API can be given, or send one its API does not know, the image is put in the form
that reaches the provider as it is; a link goes to a provider whose API takes one and is refused for one whose API
does not. Where a tool's result takes text alone, what else it holds follows it in a user message. All of it is done
at the model's generation hooks, the one point every message of every call passes, a stored thread's among them, and
the messages themselves stay as they were written.
"""

import base64
import mimetypes
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast, override
from urllib.parse import urlsplit

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    BaseMessage,
    HumanMessage,
    ToolMessage,
    convert_to_openai_image_block,
    is_data_content_block,
)
from langchain_core.outputs import ChatGenerationChunk, ChatResult

from tai42_kit.data_uri import is_data_uri, read_data_uri
from tai42_kit.llm._vendor_class import with_hooks

if TYPE_CHECKING:
    _ChatModel = BaseChatModel
else:
    # The vendor class supplies the base at runtime; a pydantic mixin would come before it in field order.
    _ChatModel = object


class ImageLinkRefusedError(ValueError):
    """An image by its link, for a provider whose API takes an image as its bytes alone."""

    def __init__(self, provider: str) -> None:
        """Name the provider and the forms that reach it."""
        super().__init__(
            f"the model provider {provider} takes an image as its bytes, never by its link: "
            "give the image as an upload, a stored file or a data: URI"
        )


class _ImageBlocksMixin(_ChatModel):
    """The generation hooks of a vendor chat model, each content block handed on in the provider's form.

    A vendor's hook may call another of them, so a block already in that form is handed on as it is.
    """

    _provider: ClassVar[str]

    @classmethod
    def _handed(cls, block: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return super()._generate(self._in_form(messages, kwargs), stop=stop, run_manager=run_manager, **kwargs)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return await super()._agenerate(self._in_form(messages, kwargs), stop=stop, run_manager=run_manager, **kwargs)

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        yield from super()._stream(self._in_form(messages, kwargs), stop=stop, run_manager=run_manager, **kwargs)

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        async for chunk in super()._astream(
            self._in_form(messages, kwargs), stop=stop, run_manager=run_manager, **kwargs
        ):
            yield chunk

    def _in_form(
        self,
        messages: list[BaseMessage],
        given: Mapping[str, Any],  # noqa: ARG002 - a provider of two APIs tells by these keywords which one is called
    ) -> list[BaseMessage]:
        """``messages`` as the API takes them; ``given`` is every keyword the call carries beside ``stop``."""
        return [
            message.model_copy(
                update={
                    "content": [self._handed(block) if isinstance(block, dict) else block for block in message.content]
                }
            )
            if isinstance(message.content, list)
            else message
            for message in messages
        ]


class _OpenAIBlocks(_ImageBlocksMixin):
    """A tool message of the chat-completions call holds text alone; the responses call takes a tool's image in it."""

    @override
    def _in_form(self, messages: list[BaseMessage], given: Mapping[str, Any]) -> list[BaseMessage]:
        model = cast("Any", self)
        if model._use_responses_api({**model._default_params, **given}):
            return messages
        return _with_tools_attachments_after(messages)


class _AnthropicBlocks(_ImageBlocksMixin):
    """The vendor's class reads a ``data:`` URI whose payload is base64 and refuses any other."""

    @classmethod
    def _handed(cls, block: dict[str, Any]) -> dict[str, Any]:
        url = _url_of(block)
        if url is None or not is_data_uri(url) or read_data_uri(url).is_base64:
            return block
        kept = {key: value for key, value in block.items() if key not in ("image_url", "url", "source_type")}
        return {**kept, "type": "image" if block["type"] == "image_url" else block["type"], **_base64_of(url)}


class _GoogleBlocks(_ImageBlocksMixin):
    """Gemini fetches a file by its URI: the vendor's class downloads a ``url`` and sends a ``file_id`` as that URI."""

    @classmethod
    def _handed(cls, block: dict[str, Any]) -> dict[str, Any]:
        url = _url_of(block)
        if url is None:
            return block
        in_chat_completions_shape = block["type"] == "image_url"
        kept = {key: value for key, value in block.items() if key not in ("image_url", "url", "source_type")}
        if in_chat_completions_shape:
            kept["type"] = "image"
        if not is_data_uri(url):
            mime = None if "mime_type" in block or kept["type"] != "image" else _image_type_of_link(url)
            return {**kept, "file_id": url, **({"mime_type": mime} if mime else {})}
        if in_chat_completions_shape:
            # The vendor's class reads this one itself, with the signature Gemini gave an image it drew.
            return block
        return {**kept, **_base64_of(url)}


class _OllamaBlocks(_ImageBlocksMixin):
    """Ollama's API takes an image's bytes alone.

    Its client reads a text naming a file of the host as that file, so the image is handed as bytes, never as text.
    """

    @classmethod
    def _handed(cls, block: dict[str, Any]) -> dict[str, Any]:
        if block.get("type") not in ("image", "image_url"):
            return block
        url = _url_of(block)
        if url is not None:
            if not is_data_uri(url):
                check_image_links(cls._provider)
                return block
            return {"type": "image", "base64": read_data_uri(url).content()}
        encoded = block.get("base64") or block.get("data")
        return {"type": "image", "base64": base64.b64decode(encoded)} if isinstance(encoded, str) else block


class _ChatCompletionsBlocks(_ImageBlocksMixin):
    """The API takes the chat-completions image; the vendor's class sends the library's own on as it is."""

    @classmethod
    def _handed(cls, block: dict[str, Any]) -> dict[str, Any]:
        if block.get("type") == "image" and is_data_content_block(block):
            return convert_to_openai_image_block(block)
        return block


def _with_tools_attachments_after(messages: list[BaseMessage]) -> list[BaseMessage]:
    """``messages``, each run of tool messages holding text alone, what else they held in one user message after it.

    The user message follows the whole run, since the answers to one message's tool calls stand together.
    """
    handed: list[BaseMessage] = []
    attached: list[dict[str, Any]] = []
    for message in messages:
        if isinstance(message, ToolMessage):
            handed.append(_with_text_alone(message, attached))
            continue
        if attached:
            handed.append(_attachments_message(attached))
            attached = []
        handed.append(message)
    if attached:
        handed.append(_attachments_message(attached))
    return handed


def _with_text_alone(message: ToolMessage, attached: list[dict[str, Any]]) -> ToolMessage:
    """``message`` with each block that is no text appended to ``attached`` and named in its place."""
    if not isinstance(message.content, list):
        return message
    content: list[str | dict[str, Any]] = []
    for block in message.content:
        if isinstance(block, dict) and block.get("type") != "text":
            attached.append(block)
            block = {"type": "text", "text": f"[attachment {len(attached)}, in the next user message]"}
        content.append(block)
    return message.model_copy(update={"content": content})


def _attachments_message(attached: list[dict[str, Any]]) -> HumanMessage:
    content: list[str | dict[str, Any]] = []
    for number, block in enumerate(attached, start=1):
        content += [{"type": "text", "text": f"[attachment {number} of the tool results]"}, block]
    return HumanMessage(content=content)


def _base64_of(uri: str) -> dict[str, Any]:
    """The bytes a ``data:`` URI holds and their type, as the library's blocks carry them."""
    read = read_data_uri(uri)
    return {"base64": base64.b64encode(read.content()).decode("ascii"), "mime_type": read.mime}


def _url_of(block: dict[str, Any]) -> str | None:
    """The URL a block names its file by, in the library's shape or the chat-completions one."""
    if block.get("type") == "image_url":
        image = block.get("image_url")
        url = image.get("url") if isinstance(image, dict) else image
    else:
        url = block.get("url") if is_data_content_block(block) else None
    return url if isinstance(url, str) else None


def _image_type_of_link(url: str) -> str | None:
    """The image type the link's own name tells, ``None`` where it tells none."""
    mime, _ = mimetypes.guess_type(urlsplit(url).path)
    return mime if mime is not None and mime.startswith("image/") else None


@dataclass(frozen=True)
class _ImageIntake:
    """How a provider takes an image: the hooks its vendor's class needs, if any, and whether its API takes a link."""

    hooks: type[_ImageBlocksMixin] | None
    takes_link: bool = True


_INTAKES: Final = {
    "openai": _ImageIntake(hooks=_OpenAIBlocks),
    "xai": _ImageIntake(hooks=None),
    "anthropic": _ImageIntake(hooks=_AnthropicBlocks),
    "google": _ImageIntake(hooks=_GoogleBlocks),
    "mistral": _ImageIntake(hooks=_ChatCompletionsBlocks),
    "huggingface": _ImageIntake(hooks=_ChatCompletionsBlocks),
    "ollama": _ImageIntake(hooks=_OllamaBlocks, takes_link=False),
}


def _intake(provider: str) -> _ImageIntake:
    intake = _INTAKES.get(provider)
    if intake is None:
        raise ValueError(f"Unsupported chat model provider: '{provider}'")
    return intake


def image_handing_class[M: BaseChatModel](provider: str, vendor: type[M]) -> type[M]:
    """The class to build ``provider``'s models from: ``vendor``, handed each image in the form its API takes."""
    hooks = _intake(provider).hooks
    return vendor if hooks is None else with_hooks(vendor, hooks, _provider=provider)


def check_image_links(provider: str) -> None:
    """Refuse an image by its link for a ``provider`` whose API takes none, with :class:`ImageLinkRefusedError`."""
    if not _intake(provider).takes_link:
        raise ImageLinkRefusedError(provider)


__all__ = ["ImageLinkRefusedError", "check_image_links", "image_handing_class"]
