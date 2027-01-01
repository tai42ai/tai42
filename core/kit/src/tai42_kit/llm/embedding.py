"""Embedding-model factory: build a cached langchain ``Embeddings`` client per provider.

The chat builders' rule (``llm/models.py``) holds here too: each kwarg handed to
:func:`get_embedding` reaches the provider — configured on its client or sent in its request — or
the build refuses it with ``ValueError`` naming it. No setting is dropped. What a provider carries is
read from its own embedding class: its declared fields that it applies, plus, for OpenAI (whose class
forwards ``model_kwargs`` into the SDK call), that call's parameters; a flat setting a provider takes
under another name or in its client options is mapped there, and the same setting given twice is
refused naming both.
"""

import asyncio
import os
from typing import Any

from langchain_core.embeddings import Embeddings

from tai42_kit.llm._carry import (
    carried,
    field_names,
    fields_lifted,
    first_try_counted,
    parameters,
    refuse_twice,
    set_client_option,
)
from tai42_kit.llm._model_cache import ModelCache
from tai42_kit.llm._ollama_client import ollama_client_options
from tai42_kit.llm._provider_build import Connection, ProviderBuild, declared, provider_build
from tai42_kit.llm._secret_kwargs import KwargsCacheKey, unwrap_secret_kwargs
from tai42_kit.llm.models import (
    _renamed,
    google_connection,
    ollama_connection,
    openai_connection,
)
from tai42_kit.llm.replay import replay_embeddings_class

_MODEL = "embedding model"

# The flat settings under the names Mistral's embedding class takes.
_MISTRAL_NAMES = {"base_url": "endpoint"}


async def get_embedding_async(provider: str, **kwargs) -> Embeddings:
    """Build (or return the running loop's cached) ``Embeddings`` client for ``provider``, off the event loop."""
    return await asyncio.to_thread(_cached_embedding.here(), provider, KwargsCacheKey(kwargs))


def get_embedding(provider: str, **kwargs) -> Embeddings:
    """Build (or return the cached) ``Embeddings`` client for ``provider`` with the given kwargs.

    A client is kept for the event loop and the connection scope it was asked for under.
    """
    return _cached_embedding.here()(provider, KwargsCacheKey(kwargs))


def _embedding_of(provider: str, kwargs_key: KwargsCacheKey) -> Embeddings:
    # The caller's original kwargs flow to the constructor untouched (no JSON
    # round trip); secrets are unwrapped only at this seam.
    return _build_embedding(provider, **unwrap_secret_kwargs(kwargs_key.kwargs))


_cached_embedding = ModelCache(_embedding_of, connects=lambda provider: embedding_build(provider).connects)


def _build_embedding(provider: str, **kwargs) -> Embeddings:
    return embedding_build(provider).build(provider, kwargs)


def embedding_build(provider: str) -> ProviderBuild[Embeddings]:
    """How ``provider``'s embedding model is built; an unknown provider raises ``ValueError``."""
    return provider_build(_EMBEDDING_BUILDS, provider, "embedding model")


def _openai_class() -> type[Any]:
    from langchain_openai import OpenAIEmbeddings

    return OpenAIEmbeddings


def _mistral_class() -> type[Any]:
    from langchain_mistralai import MistralAIEmbeddings  # pyright: ignore[reportMissingImports]

    return MistralAIEmbeddings


def _build_mistral_embedding(cls: type[Any], kwargs: dict[str, Any]) -> Embeddings:
    # ``max_concurrent_requests`` is declared but never read by the class.
    kwargs = _renamed("mistral", kwargs, _MISTRAL_NAMES)
    unsent = frozenset({"max_concurrent_requests"})
    built = carried("mistral", kwargs, cls, frozenset(), unsent=unsent, model=_MODEL)
    return first_try_counted(replay_embeddings_class(cls)(**built))


def _mistral_connection(cls: type[Any]) -> Connection:
    """The class's address and HTTP clients, and the flat names the build renames to them."""
    channel = declared(cls, "endpoint", "client", "async_client")
    return Connection(
        channel | {flat for flat, own in _MISTRAL_NAMES.items() if own in channel}, declared(cls, "api_key")
    )


def _google_class() -> type[Any]:
    from langchain_google_genai import GoogleGenerativeAIEmbeddings  # pyright: ignore[reportMissingImports]

    return GoogleGenerativeAIEmbeddings


def _build_google_embedding(cls: type[Any], kwargs: dict[str, Any]) -> Embeddings:
    # ``user_agent`` rides the client's additional headers; ``request_options`` is declared but never applied by
    # the class.
    _user_agent_header("google", kwargs, ("additional_headers", "user-agent"))
    return replay_embeddings_class(cls, shaped_by=(("output_dimensionality",), ("task_type",)))(
        **carried("google", kwargs, cls, frozenset(), unsent=frozenset({"request_options"}), model=_MODEL)
    )


def _ollama_class() -> type[Any]:
    from langchain_ollama import OllamaEmbeddings  # pyright: ignore[reportMissingImports]

    return OllamaEmbeddings


def _build_ollama_embedding(cls: type[Any], kwargs: dict[str, Any]) -> Embeddings:
    # ``timeout`` and ``api_key`` (a bearer ``authorization`` header) configure its HTTP client through
    # ``client_kwargs``; the client always sets its own user agent, so a flat ``user_agent`` is refused with the
    # other undeclared names.
    ollama_client_options("ollama", kwargs)
    return replay_embeddings_class(cls, shaped_by=(("dimensions",), ("num_ctx",)))(
        **carried("ollama", kwargs, cls, frozenset(), model=_MODEL)
    )


def _huggingface_class() -> type[Any]:
    from langchain_huggingface import HuggingFaceEmbeddings  # pyright: ignore[reportMissingImports]

    return HuggingFaceEmbeddings


# Hugging Face's class loads a local model: no address, the flat ``api_key`` its hub token.
_HUGGINGFACE_CONNECTION = Connection(frozenset(), frozenset({"api_key"}))


# The class itself splits a text into token runs and averages their vectors. ``model_kwargs`` also carries
# the call's headers, so only its request body is named.
_OPENAI_SHAPE = (
    ("dimensions",),
    ("check_embedding_ctx_length",),
    ("embedding_ctx_length",),
    ("tiktoken_enabled",),
    ("tiktoken_model_name",),
    ("allowed_special",),
    ("model_kwargs", "extra_body"),
)


# The settings that choose how the class turns a text into tokens.
_OPENAI_TOKEN_CHOICES = frozenset(
    {
        "check_embedding_ctx_length",
        "embedding_ctx_length",
        "tiktoken_enabled",
        "tiktoken_model_name",
        "allowed_special",
        "disallowed_special",
    }
)


def _build_openai_embedding(cls: type[Any], kwargs: dict[str, Any]) -> Embeddings:
    """An ``OpenAIEmbeddings`` built from flat settings.

    ``user_agent`` rides the client's default headers under the SDK's own key, ``User-Agent``, which
    the SDK merges over its default with a plain (letter-case-sensitive) dict, so the request carries
    one agent line; a caller's per-call ``extra_headers`` agent (flat or in ``model_kwargs``) would set
    it a second time and is refused. ``openai_api_version`` (alias ``api_version``), ``headers``,
    ``retry_min_seconds`` and ``retry_max_seconds`` are declared but never read by the class; it fills
    ``input`` and ``model`` in each call itself. The class sends a text as token numbers, which a server
    at an address of the caller's may not take, so there the text itself is sent unless a token setting is given.
    """
    from openai.resources import Embeddings as EmbeddingsCall

    kwargs = fields_lifted("openai", kwargs, cls)
    if field_names(cls, "base_url") & kwargs.keys() and _OPENAI_TOKEN_CHOICES.isdisjoint(kwargs):
        kwargs["check_embedding_ctx_length"] = False
    if "user_agent" in kwargs:
        _refuse_extra_headers_agent(kwargs)
    _user_agent_header("openai", kwargs, ("default_headers", "User-Agent"))
    forwardable = parameters(EmbeddingsCall.create) - {"input", "model"}
    unsent = frozenset({"openai_api_version", "api_version", "headers", "retry_min_seconds", "retry_max_seconds"})
    return replay_embeddings_class(cls, shaped_by=_OPENAI_SHAPE)(
        **carried("openai", kwargs, cls, forwardable, unsent=unsent, model=_MODEL)
    )


def _openai_sdk_clients(model: Any) -> list[tuple[Any, Any]]:
    """The OpenAI clients an ``OpenAIEmbeddings`` has, each with the model's own headers.

    A model whose key is an async function has no sync client.
    """
    return [(calls._client, model.default_headers) for calls in (model.client, model.async_client) if calls is not None]


# The loader's own names are listed one by one: ``model_kwargs`` and the mappings inside it also carry the
# hub token. ``tokenizer_kwargs`` is the loader's other name for ``processor_kwargs``.
_HUGGINGFACE_SHAPE = (
    ("encode_kwargs",),
    ("query_encode_kwargs",),
    ("multi_process",),
    ("model_kwargs", "revision"),
    ("model_kwargs", "prompts"),
    ("model_kwargs", "default_prompt_name"),
    ("model_kwargs", "truncate_dim"),
    ("model_kwargs", "backend"),
    ("model_kwargs", "processor_kwargs", "model_max_length"),
    ("model_kwargs", "tokenizer_kwargs", "model_max_length"),
    ("model_kwargs", "model_kwargs", "dtype"),
    ("model_kwargs", "model_kwargs", "torch_dtype"),
    ("model_kwargs", "model_kwargs", "file_name"),
    ("model_kwargs", "model_kwargs", "subfolder"),
)


def _build_huggingface_embedding(cls: type[Any], kwargs: dict[str, Any]) -> Embeddings:
    """A ``HuggingFaceEmbeddings`` built from flat settings.

    The class loads a local ``SentenceTransformer`` with its ``model_kwargs``, so a name it does not
    declare is carried when the loader takes it; ``api_key`` is the loader's hub ``token`` (for a
    private or gated model). The loader runs no compiled code from the hub (hub kernels) unless the
    host's ``USE_HUB_KERNELS`` or a given ``use_kernels`` says so.
    """
    if "api_key" in kwargs:
        if "token" in kwargs:
            refuse_twice("huggingface", "api_key", "token")
        set_client_option("huggingface", kwargs, ("model_kwargs", "token"), kwargs.pop("api_key"), flat="api_key")
    built = carried("huggingface", kwargs, cls, _sentence_transformer_parameters, model=_MODEL)
    # Only the torch backend has kernels; the others refuse the option.
    torch = (built.get("model_kwargs") or {}).get("backend", "torch") == "torch"
    if torch and "USE_HUB_KERNELS" not in os.environ:
        path = ("model_kwargs", "model_kwargs", "use_kernels")
        set_client_option("huggingface", built, path, False, flat="use_kernels", keep=True)
    return replay_embeddings_class(cls, shaped_by=_HUGGINGFACE_SHAPE)(**built)


def _sentence_transformer_parameters(*_: Any) -> frozenset[str]:
    """What ``sentence_transformers.SentenceTransformer`` takes beside the model name and cache folder."""
    from sentence_transformers import SentenceTransformer  # pyright: ignore[reportMissingImports]

    return parameters(SentenceTransformer.__init__) - {"model_name_or_path", "cache_folder"}


def _refuse_extra_headers_agent(kwargs: dict[str, Any]) -> None:
    """Refuse a flat ``user_agent`` beside an agent in the OpenAI call's ``extra_headers``."""
    places = {
        "extra_headers": kwargs.get("extra_headers"),
        "model_kwargs['extra_headers']": (kwargs.get("model_kwargs") or {}).get("extra_headers"),
    }
    for place, headers in places.items():
        for name in headers or {}:
            if name.lower() == "user-agent":
                refuse_twice("openai", "user_agent", f"{place}[{name!r}]")


def _user_agent_header(provider: str, kwargs: dict[str, Any], path: tuple[str, ...]) -> None:
    """Move a flat ``user_agent`` to the header option at ``path`` of the provider's client."""
    if "user_agent" in kwargs:
        set_client_option(provider, kwargs, path, kwargs.pop("user_agent"), flat="user_agent", header=True)


_EMBEDDING_BUILDS: dict[str, ProviderBuild[Embeddings]] = {
    "openai": ProviderBuild(
        _openai_class, openai_connection, _build_openai_embedding, header_reading_clients=_openai_sdk_clients
    ),
    "mistral": ProviderBuild(_mistral_class, _mistral_connection, _build_mistral_embedding, _MISTRAL_NAMES),
    "google": ProviderBuild(_google_class, google_connection, _build_google_embedding),
    "ollama": ProviderBuild(_ollama_class, ollama_connection, _build_ollama_embedding),
    "huggingface": ProviderBuild(
        _huggingface_class, lambda _cls: _HUGGINGFACE_CONNECTION, _build_huggingface_embedding, connects=False
    ),
}
