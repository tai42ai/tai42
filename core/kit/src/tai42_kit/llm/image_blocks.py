"""The form each provider's chat model is handed an image in, so that the platform fetches none.

A message holds an image by its link, as a ``data:`` URI or as base64. Where a provider's own chat model would
download a link, refuse a form its API can be given, or send one its API does not know, the image is put in the form
that reaches the provider as it is; a link goes to a provider whose API takes one and is refused for one whose API
does not. It is done at the model's generation hooks, the one point every message of every call passes, a stored
thread's among them, and the messages themselves stay as they were written.
"""

import base64
import mimetypes
from collections.abc import AsyncIterator, Iterator
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote_to_bytes, urlsplit

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, convert_to_openai_image_block, is_data_content_block
from langchain_core.outputs import ChatGenerationChunk, ChatResult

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

    @staticmethod
    def _handed(block: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return super()._generate(self._in_form(messages), stop=stop, run_manager=run_manager, **kwargs)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return await super()._agenerate(self._in_form(messages), stop=stop, run_manager=run_manager, **kwargs)

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        yield from super()._stream(self._in_form(messages), stop=stop, run_manager=run_manager, **kwargs)

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        async for chunk in super()._astream(self._in_form(messages), stop=stop, run_manager=run_manager, **kwargs):
            yield chunk

    def _in_form(self, messages: list[BaseMessage]) -> list[BaseMessage]:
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


class _GoogleBlocks(_ImageBlocksMixin):
    """Gemini fetches a file by its URI: the vendor's class downloads a ``url`` and sends a ``file_id`` as that URI."""

    @staticmethod
    def _handed(block: dict[str, Any]) -> dict[str, Any]:
        url = _url_of(block)
        if url is None:
            return block
        in_chat_completions_shape = block["type"] == "image_url"
        kept = {key: value for key, value in block.items() if key not in ("image_url", "url", "source_type")}
        if in_chat_completions_shape:
            kept["type"] = "image"
        if not _is_data_uri(url):
            mime = None if "mime_type" in block or kept["type"] != "image" else _image_type_of_link(url)
            return {**kept, "file_id": url, **({"mime_type": mime} if mime else {})}
        if in_chat_completions_shape:
            # The vendor's class reads this one itself, with the signature Gemini gave an image it drew.
            return block
        mime, data = _read_data_uri(url)
        return {**kept, "base64": base64.b64encode(data).decode("ascii"), "mime_type": mime}


class _OllamaBlocks(_ImageBlocksMixin):
    """Ollama's API takes an image's bytes alone.

    Its client reads a text naming a file of the host as that file, so the image is handed as bytes, never as text.
    """

    @staticmethod
    def _handed(block: dict[str, Any]) -> dict[str, Any]:
        if block.get("type") not in ("image", "image_url"):
            return block
        url = _url_of(block)
        if url is not None:
            if not _is_data_uri(url):
                raise ImageLinkRefusedError("ollama")
            return {"type": "image", "base64": _read_data_uri(url)[1]}
        encoded = block.get("base64") or block.get("data")
        return {"type": "image", "base64": base64.b64decode(encoded)} if isinstance(encoded, str) else block


class _ChatCompletionsBlocks(_ImageBlocksMixin):
    """The API takes the chat-completions image; the vendor's class sends the library's own on as it is."""

    @staticmethod
    def _handed(block: dict[str, Any]) -> dict[str, Any]:
        if block.get("type") == "image" and is_data_content_block(block):
            return convert_to_openai_image_block(block)
        return block


def _url_of(block: dict[str, Any]) -> str | None:
    """The URL a block names its file by, in the library's shape or the chat-completions one."""
    if block.get("type") == "image_url":
        image = block.get("image_url")
        url = image.get("url") if isinstance(image, dict) else image
    else:
        url = block.get("url") if is_data_content_block(block) else None
    return url if isinstance(url, str) else None


def _is_data_uri(url: str) -> bool:
    return urlsplit(url).scheme == "data"


def _read_data_uri(uri: str) -> tuple[str, bytes]:
    """The type and the bytes of a ``data:`` URI."""
    header, comma, payload = uri.partition(",")
    if not comma:
        raise ValueError(f"a data: URI needs a ',' before its content: {uri[:64]!r}")
    mime, *parameters = header.partition(":")[2].split(";")
    return mime, base64.b64decode(payload) if "base64" in parameters else unquote_to_bytes(payload)


def _image_type_of_link(url: str) -> str | None:
    """The image type the link's own name tells, ``None`` where it tells none."""
    mime, _ = mimetypes.guess_type(urlsplit(url).path)
    return mime if mime is not None and mime.startswith("image/") else None


def image_handing_class[M: BaseChatModel](provider: str, vendor: type[M]) -> type[M]:
    """The class to build ``provider``'s models from: ``vendor``, handed each image in the form its API takes."""
    match provider:
        case "openai" | "xai" | "anthropic":
            return vendor
        case "google":
            return with_hooks(vendor, _GoogleBlocks)
        case "mistral" | "huggingface":
            return with_hooks(vendor, _ChatCompletionsBlocks)
        case "ollama":
            return with_hooks(vendor, _OllamaBlocks)
    raise ValueError(f"Unsupported chat model provider: '{provider}'")


def check_image_links(provider: str) -> None:
    """Refuse an image by its link for a ``provider`` whose API takes none, with :class:`ImageLinkRefusedError`."""
    match provider:
        case "openai" | "xai" | "anthropic" | "google" | "mistral" | "huggingface":
            return
        case "ollama":
            raise ImageLinkRefusedError(provider)
    raise ValueError(f"Unsupported chat model provider: '{provider}'")


__all__ = ["ImageLinkRefusedError", "check_image_links", "image_handing_class"]
