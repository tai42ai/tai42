"""Provider-keyed construction of LangChain chat models.

One rule holds for every provider, here and in the embedding builders (``llm/embedding.py``): each
kwarg handed to :func:`get_llm` reaches the provider — a connection setting (model, key, base URL,
timeout) is configured on the provider's client, a generation setting is sent in its request — or
the build refuses it with ``ValueError`` naming it. No setting is dropped. What a provider can carry
is read from its own client: the chat model's declared fields (by name or alias) that it applies,
plus, where the chat model forwards its ``model_kwargs`` into the SDK call, the parameters of the
call that chat model makes (any name for Mistral, whose chat model writes them into its JSON request
body). A name the kit carries that the chat model does not declare is passed to it as
``model_kwargs``; a flat setting a provider takes under another name or in its client options is
mapped there, and the same setting given twice is refused naming both. One case the build cannot see:
OpenAI and xAI chat models switch to the responses call when a built-in tool is bound later (a
``gpt-6`` model when any tool is bound), and a setting only the chat-completions call takes then fails
that first call with ``TypeError``, before any request is sent.
"""

import asyncio
import copy
import re
from collections.abc import Callable, Mapping
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage
from pydantic import BaseModel
from tai42_contract.tools import TOOL_NAME_MAX_LEN

from tai42_kit.llm._carry import (
    NO_KEY,
    carried,
    declared_names,
    field_names,
    is_blank,
    parameters,
    refuse,
    refuse_twice,
    set_client_option,
)
from tai42_kit.llm._model_cache import ModelCache
from tai42_kit.llm._provider_build import Connection, ProviderBuild, declared, provider_build
from tai42_kit.llm._secret_kwargs import KwargsCacheKey, unwrap_secret_kwargs
from tai42_kit.llm.image_blocks import image_handing_class
from tai42_kit.llm.model_label import model_label
from tai42_kit.llm.replay import replay_chat_model_class
from tai42_kit.utils.data.json_schema_util import (
    adapt_native_schema,
    count_optional_properties,
    count_union_or_type_array_nodes,
    find_ref_cycle,
    has_array_constraint,
    has_complex_enum_member,
    has_numeric_constraint,
    has_open_additional_properties,
    has_ref_with_allof,
    iter_schema_nodes,
    native_representability_reason,
)


class ToolNameTooLongError(ValueError):
    """A tool name is longer than a bound tool name may be."""


def check_tool_name(name: str) -> None:
    """Refuse a tool name longer than :data:`~tai42_contract.tools.TOOL_NAME_MAX_LEN`.

    The bound is the strictest among the providers a bound tool is sent to; a longer name is
    refused, never truncated (a truncated name would name a different tool).
    """
    if len(name) > TOOL_NAME_MAX_LEN:
        raise ToolNameTooLongError(
            f"tool name {name!r} is {len(name)} characters; a bound tool name may be at most {TOOL_NAME_MAX_LEN}"
        )


async def get_llm_async(provider: str, **kwargs) -> BaseChatModel:
    """Build (or return the running loop's cached) chat model for ``provider`` in a worker thread, off the loop."""
    return await asyncio.to_thread(_llm_from, _cached_llm.here(), provider, kwargs)


def get_llm(provider: str, **kwargs) -> BaseChatModel:
    """Build (or return the cached) chat model for ``provider`` with the given kwargs.

    A model is kept for the event loop it was asked for on.

    A set ``reasoning_effort`` is validated against the built model's declared
    capability after construction: the generic effort lever reaches the provider
    constructor as a kwarg, and a level the model does not declare is refused loudly
    here (see :func:`_validate_reasoning_effort`) rather than failing opaquely on the
    wire.
    """
    return _llm_from(_cached_llm.here(), provider, kwargs)


def _llm_from(
    cached: Callable[[str, KwargsCacheKey], BaseChatModel], provider: str, kwargs: dict[str, Any]
) -> BaseChatModel:
    llm = cached(provider, KwargsCacheKey(kwargs))
    _validate_reasoning_effort(llm, kwargs.get("reasoning_effort"))
    return llm


@ModelCache
def _cached_llm(provider: str, kwargs_key: KwargsCacheKey) -> BaseChatModel:
    # The caller's original kwargs flow to the constructor untouched (no JSON
    # round trip); secrets are unwrapped only at this seam.
    return _build_llm(provider, **unwrap_secret_kwargs(kwargs_key.kwargs))


def _chat_model_class[M: BaseChatModel](provider: str, vendor: type[M]) -> type[M]:
    """The class to build ``vendor`` models from; a recording holds the messages as they were written."""
    return replay_chat_model_class(image_handing_class(provider, vendor))


def _build_llm(provider: str, **kwargs) -> BaseChatModel:
    return chat_build(provider).build(provider, kwargs)


def chat_build(provider: str) -> ProviderBuild[BaseChatModel]:
    """How ``provider``'s chat model is built; an unknown provider raises ``ValueError``."""
    return provider_build(_CHAT_BUILDS, provider, "chat model")


def _anthropic_class() -> type[Any]:
    from langchain_anthropic import ChatAnthropic  # pyright: ignore[reportMissingImports]

    return ChatAnthropic


def _build_anthropic_chat(cls: type[Any], kwargs: dict[str, Any]) -> BaseChatModel:
    return _chat_model_class("anthropic", cls)(**carried("anthropic", kwargs, cls, _anthropic_call_parameters))


def _mistral_class() -> type[Any]:
    from langchain_mistralai import ChatMistralAI  # pyright: ignore[reportMissingImports]

    return ChatMistralAI


def _build_mistral_chat(cls: type[Any], kwargs: dict[str, Any]) -> BaseChatModel:
    # The chat model declares ``max_concurrent_requests`` but never reads it, and its API takes no
    # ``api_version``, which it would write into the request body.
    unsent = frozenset({"max_concurrent_requests", "api_version"})
    chat: Any = _chat_model_class("mistral", cls)(**carried("mistral", kwargs, cls, None, unsent=unsent))
    # The chat model has a temperature of its own and takes no null one; only a given one is sent.
    if "temperature" not in chat.model_fields_set:
        chat.temperature = None
    return chat


def _openai_class() -> type[Any]:
    from langchain_openai import ChatOpenAI

    return ChatOpenAI


def _build_openai_chat(cls: type[Any], kwargs: dict[str, Any]) -> BaseChatModel:
    from openai import Timeout

    # The chat model streams no usage figures under a base URL unless asked to.
    built = carried("openai", {"stream_usage": True, **kwargs}, cls, _openai_call_parameters)
    # Given a plain timeout, the chat model takes its HTTP clients from a process-wide cache, one for every event
    # loop; a ``Timeout``, which has no hash, gets it clients of its own.
    timeout = next((name for name in field_names(cls, "timeout") if name in built), "timeout")
    built[timeout] = Timeout(built.get(timeout))
    return _chat_model_class("openai", cls)(**built)


def _google_class() -> type[Any]:
    from langchain_google_genai import ChatGoogleGenerativeAI  # pyright: ignore[reportMissingImports]

    return ChatGoogleGenerativeAI


def _build_google_chat(cls: type[Any], kwargs: dict[str, Any]) -> BaseChatModel:
    # The chat model declares ``model_kwargs`` but never sends it, and has a temperature of its own.
    kwargs = {"temperature": None, **kwargs}
    return _chat_model_class("google", cls)(
        **carried("google", kwargs, cls, frozenset(), unsent=frozenset({"model_kwargs"}))
    )


def google_connection(cls: type[Any]) -> Connection:
    """The connection of Google's chat or embedding class ``cls``: its address and its HTTP client's options.

    A call on its own channel in Vertex mode is refused: the library hands a Vertex client no key of the call.
    """
    return Connection(declared(cls, "base_url", "client_args"), declared(cls, "api_key"), check=_refuse_vertex_mode)


def _refuse_vertex_mode(given: Mapping[str, Any]) -> None:
    from langchain_google_genai._common import _will_use_vertexai  # pyright: ignore[reportMissingImports]

    if _will_use_vertexai(dict(given)):
        raise ValueError(
            "google: a call on its own channel cannot run in Vertex mode (`vertexai`, `project`, `credentials`, "
            "or the host's `GOOGLE_GENAI_USE_VERTEXAI`): the library hands a Vertex client no key of the call "
            "and sends the host's credentials"
        )


def _xai_class() -> type[Any]:
    from langchain_xai import ChatXAI  # pyright: ignore[reportMissingImports]

    return ChatXAI


# Connection settings inherited from the OpenAI chat model that xAI's client build never reads.
_XAI_UNREAD = frozenset(
    {
        "openai_api_base",
        "openai_api_key",
        "openai_organization",
        "organization",
        "openai_proxy",
        "http_socket_options",
    }
)


def _build_xai_chat(cls: type[Any], kwargs: dict[str, Any]) -> BaseChatModel:
    return _chat_model_class("xai", cls)(**carried("xai", kwargs, cls, _openai_call_parameters, unsent=_XAI_UNREAD))


def _ollama_class() -> type[Any]:
    from langchain_ollama import ChatOllama  # pyright: ignore[reportMissingImports]

    return ChatOllama


def _huggingface_class() -> type[Any]:
    from langchain_huggingface import ChatHuggingFace  # pyright: ignore[reportMissingImports]

    return ChatHuggingFace


def _probe(model_cls: type[BaseModel], built: dict[str, Any], forwarded: dict[str, Any]) -> Any:
    """A ``model_cls`` built with the same settings, to ask which SDK call it makes.

    It is handed a copy of ``forwarded``: the chat model moves a declared field out of the
    ``model_kwargs`` it is given, and the caller's entries must reach the model the build returns.
    """
    return model_cls(**built, **({"model_kwargs": dict(forwarded)} if forwarded else {}))


def _openai_call_parameters(
    model_cls: type[BaseModel], built: dict[str, Any], forwarded: dict[str, Any]
) -> frozenset[str]:
    """The parameters of the OpenAI SDK call the configured chat model makes.

    The chat model picks the responses call or the chat-completions call from its own settings and
    the request it builds (``BaseChatOpenAI._use_responses_api``); the kit asks it, on a model built
    with the same settings, which one a request without tools takes.
    """
    from openai.resources.chat import Completions
    from openai.resources.responses import Responses

    probe = _probe(model_cls, built, forwarded)
    call = Responses.create if probe._use_responses_api(probe._default_params) else Completions.create
    # The chat model fills the conversation, the model and streaming itself.
    return parameters(call) - {"messages", "input", "model", "stream"}


def _anthropic_call_parameters(
    model_cls: type[BaseModel], built: dict[str, Any], forwarded: dict[str, Any]
) -> frozenset[str]:
    """The parameters of the Anthropic SDK call the configured chat model makes.

    The chat model calls the beta messages endpoint when its request carries ``betas`` and the plain
    one otherwise (``ChatAnthropic._create``); the kit builds that request, without tools, on a model
    built with the same settings.
    """
    from anthropic.resources import Messages  # pyright: ignore[reportMissingImports]
    from anthropic.resources.beta import Messages as BetaMessages  # pyright: ignore[reportMissingImports]

    probe = _probe(model_cls, built, forwarded)
    payload = probe._get_request_payload([HumanMessage("")])
    # The chat model fills the conversation, the model and streaming itself.
    return parameters(BetaMessages.create if "betas" in payload else Messages.create) - {"messages", "model", "stream"}


def _renamed(provider: str, kwargs: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    """``kwargs`` with each flat name in ``names`` under the provider's name, refusing both given."""
    for flat, own in names.items():
        if flat in kwargs and own in kwargs:
            refuse_twice(provider, flat, own)
    return {names.get(key, key): value for key, value in kwargs.items()}


# The flat chat-model settings under the names Ollama's chat model takes.
_OLLAMA_NAMES = {"max_tokens": "num_predict", "reasoning_effort": "reasoning"}


def chat_setting_names(provider: str, name: str) -> frozenset[str]:
    """Every name ``provider``'s chat build takes the setting ``name`` under."""
    renamed = _OLLAMA_NAMES if provider == "ollama" else {}
    names = field_names(chat_build(provider).import_class(), renamed.get(name, name)) | {name}
    return names | {flat for flat, own in renamed.items() if own in names}


def _build_ollama_chat(cls: type[Any], kwargs: dict[str, Any]) -> BaseChatModel:
    """A ``ChatOllama`` built from flat settings.

    ``max_tokens`` is sent as ``num_predict`` and ``reasoning_effort`` as its reasoning level
    (``reasoning``, sent as ``think``); ``timeout`` and ``api_key`` (a bearer ``authorization``
    header) configure its HTTP client through ``client_kwargs``. ``ChatOllama`` forwards no
    constructor name outside its declared fields, so every other name must be one of them.
    """
    renamed = _renamed("ollama", kwargs, _OLLAMA_NAMES)
    _ollama_client_options("ollama", renamed)
    return _chat_model_class("ollama", cls)(**carried("ollama", renamed, cls, frozenset()))


# The containers whose entries reach Ollama's HTTP clients: shared, then per client.
_OLLAMA_CLIENT_OVERRIDES = ("sync_client_kwargs", "async_client_kwargs")


def ollama_connection(cls: type[Any]) -> Connection:
    """The connection of Ollama's chat or embedding class ``cls``.

    Its address and the containers of its HTTP clients' options are its channel. It declares no key: the build
    takes the flat ``api_key``, or a key in another form (:func:`ollama_key_elsewhere`).
    """
    return Connection(
        declared(cls, "base_url", "client_kwargs", *_OLLAMA_CLIENT_OVERRIDES),
        frozenset({"api_key"}),
        ollama_key_elsewhere,
    )


def _ollama_client_options(provider: str, kwargs: dict[str, Any]) -> None:
    """Move ``timeout`` and ``api_key`` into Ollama's ``client_kwargs`` (its HTTP clients' options).

    ``api_key`` becomes a bearer ``authorization`` header; credentials in the ``base_url`` (with or
    without a scheme) become the ``Authorization`` header the library's own ``parse_url_with_auth`` gives
    them, set here too so that a per-client override holding its own headers keeps them. The same option
    set another way — in ``client_kwargs`` or a per-client ``sync_client_kwargs`` / ``async_client_kwargs``
    (header names compared without letter case), or as both an ``api_key`` and address credentials — is
    refused as given twice, so the sync and the async client never send different values. The stand-in
    key (:data:`NO_KEY`) is the exception: a client given a key keeps it, and one given none gets the stand-in.
    """
    if "timeout" in kwargs:
        set_client_option(
            provider,
            kwargs,
            ("client_kwargs", "timeout"),
            kwargs.pop("timeout"),
            flat="timeout",
            also=_OLLAMA_CLIENT_OVERRIDES,
        )
    address_key = _ollama_address_authorization(kwargs)
    if "api_key" in kwargs:
        if address_key is not None:
            refuse_twice(provider, "api_key", "base_url")
        api_key = kwargs.pop("api_key")
        key, flat, stand_in = f"Bearer {api_key}", "api_key", api_key == NO_KEY
    elif address_key is not None:
        key, flat, stand_in = address_key, "base_url", False
    else:
        return
    set_client_option(
        provider,
        kwargs,
        ("client_kwargs", "headers", "authorization"),
        key,
        flat=flat,
        header=True,
        also=_OLLAMA_CLIENT_OVERRIDES,
        keep=stand_in,
    )


def _ollama_address_authorization(kwargs: Mapping[str, Any]) -> str | None:
    """The ``Authorization`` value of the credentials in Ollama's ``base_url``, or ``None`` where it has none.

    The address is read with the library's own ``parse_url_with_auth``.
    """
    from langchain_ollama._utils import parse_url_with_auth  # pyright: ignore[reportMissingImports]

    _, url_auth = parse_url_with_auth(kwargs.get("base_url"))
    return url_auth["Authorization"] if url_auth else None


def ollama_key_elsewhere(kwargs: Mapping[str, Any]) -> bool:
    """Whether ``kwargs`` give both of Ollama's HTTP clients a key other than ``api_key``.

    Credentials in the ``base_url`` reach both. An ``authorization`` header reaches a client from its own
    override's headers, or from the shared ones where its override holds no headers.
    """
    if _ollama_address_authorization(kwargs) is not None:
        return True
    shared = kwargs.get("client_kwargs") or {}
    headers = [{**shared, **(kwargs.get(override) or {})}.get("headers") or {} for override in _OLLAMA_CLIENT_OVERRIDES]
    return all(
        any(name.lower() == "authorization" and not is_blank(value) for name, value in own.items()) for own in headers
    )


# What ``ChatHuggingFace`` fills itself in each chat-completion call.
_HUGGINGFACE_MANAGED = frozenset(
    {"messages", "model", "stream", "stream_options", "tools", "tool_choice", "response_format"}
)
# The chat model's own fields its chat path applies, beyond the generic chat-model ones.
_HUGGINGFACE_CHAT_FIELDS = frozenset({"streaming", "stream_usage"})


def _build_huggingface_chat(
    cls: type[Any],
    *,
    model: str,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout: int | None = None,
    max_tokens: int | None = None,
    **kwargs: Any,
) -> BaseChatModel:
    """A ``ChatHuggingFace`` over a hosted Hugging Face Inference endpoint, built from flat settings.

    ``ChatHuggingFace`` wraps a required ``llm``; the flat settings carry a hosted model's shape, so
    the wrapped model is a ``HuggingFaceEndpoint`` configured with the connection settings: the hub
    model ``model``, or, when ``base_url`` is set, the server at that URL, which is sent ``model`` in
    each request's body unless ``extra_body`` names one (the library names none to a server at a
    URL); ``timeout``. ``api_key`` is the hub token for a hub model; for a ``base_url`` it is sent as
    a bearer ``authorization`` header on every request (the endpoint hands its token only to
    huggingface.co and hf.space hosts).
    The chat path sends ``max_tokens`` and its ``model_kwargs`` in each chat-completion call, so
    every generation setting goes there, and it must be a parameter
    ``huggingface_hub.InferenceClient.chat_completion`` accepts. The endpoint's own sampling and
    length defaults are not sent: only configured settings are.
    """
    from huggingface_hub import InferenceClient  # pyright: ignore[reportMissingImports]
    from langchain_huggingface import HuggingFaceEndpoint  # pyright: ignore[reportMissingImports]

    request = parameters(InferenceClient.chat_completion) - _HUGGINGFACE_MANAGED
    chat_fields = declared_names(BaseChatModel) | _HUGGINGFACE_CHAT_FIELDS
    forwarded = {key: value for key, value in kwargs.items() if key in request}
    chat_kwargs = {key: value for key, value in kwargs.items() if key in chat_fields and key not in request}
    refuse("huggingface", [key for key in kwargs if key not in forwarded and key not in chat_kwargs])

    endpoint_kwargs: dict[str, Any] = {"endpoint_url": base_url} if base_url else {"repo_id": model}
    if base_url:
        # The library names no model to a server at a URL; the body is where the server reads one.
        forwarded["extra_body"] = {"model": model, **(forwarded.get("extra_body") or {})}
    if api_key is not None and base_url:
        endpoint_kwargs["server_kwargs"] = {"headers": {"authorization": f"Bearer {api_key}"}}
    elif api_key is not None:
        endpoint_kwargs["huggingfacehub_api_token"] = api_key
    if timeout is not None:
        endpoint_kwargs["timeout"] = timeout
    endpoint = HuggingFaceEndpoint(**endpoint_kwargs, temperature=None, top_p=None, typical_p=None)
    chat = _chat_model_class("huggingface", cls)(llm=endpoint, model_kwargs=forwarded, **chat_kwargs)
    # The chat model copies the endpoint's length default (``max_new_tokens``) when it has none of
    # its own; only a configured ``max_tokens`` is sent.
    chat.max_tokens = max_tokens
    return chat


def openai_connection(cls: type[Any]) -> Connection:
    """The connection of OpenAI's chat or embedding class ``cls``: its address, its proxy and its HTTP clients."""
    return Connection(
        declared(cls, "base_url", "openai_proxy", "http_client", "http_async_client"), declared(cls, "api_key")
    )


# The flat settings Hugging Face's chat build takes its address and its key under.
_HUGGINGFACE_CONNECTION = Connection(frozenset({"base_url"}), frozenset({"api_key"}))

_CHAT_BUILDS: dict[str, ProviderBuild[BaseChatModel]] = {
    "anthropic": ProviderBuild(
        _anthropic_class,
        lambda cls: Connection(declared(cls, "base_url", "anthropic_proxy"), declared(cls, "api_key")),
        _build_anthropic_chat,
    ),
    "mistral": ProviderBuild(
        _mistral_class,
        lambda cls: Connection(declared(cls, "base_url", "client", "async_client"), declared(cls, "api_key")),
        _build_mistral_chat,
    ),
    "openai": ProviderBuild(_openai_class, openai_connection, _build_openai_chat),
    "google": ProviderBuild(_google_class, google_connection, _build_google_chat),
    "xai": ProviderBuild(
        _xai_class,
        lambda cls: Connection(declared(cls, "base_url", "http_client", "http_async_client"), declared(cls, "api_key")),
        _build_xai_chat,
    ),
    "ollama": ProviderBuild(_ollama_class, ollama_connection, _build_ollama_chat),
    "huggingface": ProviderBuild(
        _huggingface_class,
        lambda _cls: _HUGGINGFACE_CONNECTION,
        lambda cls, kwargs: _build_huggingface_chat(cls, **kwargs),
    ),
}


def _validate_reasoning_effort(llm: BaseChatModel, effort: Any) -> None:
    """Refuse a ``reasoning_effort`` the built model does not declare, naming the levels it does.

    When the model's generic profile declares a non-empty ``reasoning_effort_levels``
    and ``effort`` is not among them, raise ``ValueError``. When the profile declares
    no levels the value passes through and the provider answers loudly on the wire
    (nothing the platform can check). An unset ``effort`` is a no-op.
    """
    if effort is None:
        return
    profile = getattr(llm, "profile", None) or {}
    levels = profile.get("reasoning_effort_levels")
    if isinstance(levels, list) and levels and effort not in levels:
        raise ValueError(
            f"reasoning_effort {effort!r} is not a declared level for model {model_label(llm)!r}; "
            f"declared levels: {levels}"
        )


def supports_native_structured_output(provider: str) -> bool:
    """Whether the kit can bind ``provider``'s native structured-output grammar.

    The ``match`` names every provider :func:`_build_llm` builds, so a provider name never leaves this
    module and an unknown provider is refused loudly. ``anthropic`` binds through its
    ``output_config``; ``openai``/``xai`` take the OpenAI-shaped ``response_format`` kwarg
    (consumed by ``langchain-openai`` and its ``ChatXAI`` subclass); ``google`` takes its
    own ``response_json_schema`` kwarg. ``mistral``/``ollama``/``huggingface`` have no
    verified native binding here, so they return ``False`` and take the tool tier —
    explicit, never a silent inert bind.
    """
    match provider:
        case "anthropic" | "openai" | "xai" | "google":
            return True
        case "mistral" | "ollama" | "huggingface":
            return False
    raise ValueError(f"Unsupported chat model provider: '{provider}'")


def shape_native_schema(provider: str, schema: dict[str, Any]) -> dict[str, Any]:
    """The schema to send to ``provider``'s native grammar: the shape its binder carries.

    ``anthropic`` binds the authored schema DIRECTLY and VERBATIM, so it is returned as a
    by-value copy with its content UNCHANGED (its native binder carries the full authored
    shape, judged against its own documented contract — a distinct object, never a rewrite).
    ``openai``/``xai``/``google`` take the minimal, value-preserving
    adaptations (:func:`~tai42_kit.utils.data.json_schema_util.adapt_native_schema`): a
    nullable/multi ``"type"`` array becomes an ``anyOf`` of single-type members, a
    single-type type-less ``enum``/``const`` gets its type, and a mixed type-less ``enum``
    is left bare (reported non-representable, never inflated). The ``match`` names
    every provider :func:`_build_llm` builds, so a provider name never leaves this module. A provider with no
    native binding (and an unknown one) raises loudly — the caller gates on
    :func:`supports_native_structured_output` first.
    """
    match provider:
        case "anthropic":
            return copy.deepcopy(schema)
        case "openai" | "xai" | "google":
            return adapt_native_schema(schema)
        case "mistral" | "ollama" | "huggingface":
            raise ValueError(f"provider '{provider}' has no native structured-output binding")
    raise ValueError(f"Unsupported chat model provider: '{provider}'")


def native_structured_output_kwargs(provider: str, name: str, schema: dict[str, Any]) -> dict[str, Any]:
    """The constructor-bind kwargs that force ``provider``'s native structured output for ``schema``.

    ``schema`` is the shape :func:`shape_native_schema` produced for the provider (what the
    provider receives); ``name`` is the structured-output name. ``anthropic`` binds the
    schema directly and verbatim through its ``output_config``; ``openai``/``xai`` take the
    OpenAI-shaped ``response_format`` with the named ``json_schema``, the schema titled ``name``
    too, which is where the library reads the name it sends; ``google`` takes its own
    ``response_json_schema``. The ``match`` names every provider :func:`_build_llm` builds. A provider with no
    native binding (and an unknown one) raises loudly — the caller gates on
    :func:`supports_native_structured_output` first, so reaching a non-native provider here is
    a bug, never a silent no-op bind.
    """
    match provider:
        case "anthropic":
            return {"output_config": {"format": {"type": "json_schema", "schema": schema}}}
        case "openai" | "xai":
            named = {"name": name, "schema": {**schema, "title": name}}
            return {"response_format": {"type": "json_schema", "json_schema": named}}
        case "google":
            return {"response_mime_type": "application/json", "response_json_schema": schema}
        case "mistral" | "ollama" | "huggingface":
            raise ValueError(f"provider '{provider}' has no native structured-output binding")
    raise ValueError(f"Unsupported chat model provider: '{provider}'")


def native_binding_makes_tools_strict(provider: str, llm: BaseChatModel) -> bool:
    """Whether ``provider``'s native structured output, bound to ``llm``, makes every tool bound beside it strict.

    A strict tool has every field of its arguments made required, and a schema the strict form does not
    take is refused by the provider. ``openai``/``xai`` are bound so on the chat-completions call, not on
    the responses call. The ``match`` names every provider :func:`_build_llm` builds; an unknown one is
    refused loudly.
    """
    match provider:
        case "openai" | "xai":
            return not getattr(llm, "use_responses_api", False)
        case "anthropic" | "google" | "mistral" | "ollama" | "huggingface":
            return False
    raise ValueError(f"Unsupported chat model provider: '{provider}'")


# What may stand beside an ``anyOf``: annotations, and the definitions a ``$ref`` names.
_BESIDE_ANY_OF = frozenset(
    {
        "$comment",
        "$defs",
        "$id",
        "$schema",
        "anyOf",
        "default",
        "definitions",
        "deprecated",
        "description",
        "examples",
        "readOnly",
        "title",
        "writeOnly",
    }
)

# An escaped character, or the opening of a lookaround or of a named backreference.
_PATTERN_PARTS = re.compile(r"\\(?P<escaped>.)|(?P<group>\(\?(?:<?[=!]|P=))", re.DOTALL)
# The escapes that open a backreference or stand for a word boundary.
_UNSUPPORTED_ESCAPES = frozenset("123456789kbB")


def _has_unsupported_pattern(node: dict[str, Any]) -> bool:
    """Whether ``node``'s ``pattern`` holds a backreference, a lookaround or a word boundary."""
    pattern = node.get("pattern")
    return isinstance(pattern, str) and any(
        part["group"] is not None or part["escaped"] in _UNSUPPORTED_ESCAPES
        for part in _PATTERN_PARTS.finditer(pattern)
    )


#: The per-node constructs Anthropic's documented structured-output contract does not
#: support, paired with the vendor-neutral reason that names each (a JSON path is appended).
_ANTHROPIC_UNSUPPORTED_NODE_CONSTRUCTS = (
    (lambda node: "oneOf" in node, "a oneOf"),
    (lambda node: "not" in node, "a not"),
    (lambda node: "anyOf" in node and not _BESIDE_ANY_OF.issuperset(node), "an anyOf beside other keywords"),
    (has_ref_with_allof, "allOf combined with $ref"),
    (has_numeric_constraint, "a numeric constraint"),
    (_has_unsupported_pattern, "a string pattern with a backreference, a lookaround or a word boundary"),
    (has_array_constraint, "an array constraint"),
    (has_complex_enum_member, "a complex type as an enum member"),
    (has_open_additional_properties, "an object with additionalProperties not false"),
)
#: Documented counted limits a schema must not exceed on its own (the internal grammar-size
#: limit is not pre-checkable and is left to the vendor's call-time error).
_ANTHROPIC_MAX_UNION_OR_TYPE_ARRAY_PARAMS = 16
_ANTHROPIC_MAX_OPTIONAL_PARAMS = 24


def _anthropic_representability_reason(schema: dict[str, Any]) -> str | None:
    """Why ``schema`` is outside Anthropic's documented structured-output contract, or ``None``.

    Returns a vendor-neutral description with a JSON path of the FIRST failing construct or
    counted limit. Checks, in order: a recursive schema (a ``$ref`` cycle); then, per node in
    document order, ``oneOf``, ``not``, ``anyOf`` beside a keyword that is no annotation,
    ``allOf`` combined with ``$ref``, a numeric constraint, a ``pattern`` with a backreference,
    a lookaround or a word boundary, an array constraint beyond a ``minItems`` of 0 or 1, a
    complex type as an ``enum`` member, and an object opening its
    ``additionalProperties``; then the counted limits — more than 16 parameters using
    ``anyOf`` or type arrays, and more than 24 optional parameters. Everything the contract
    allows is carried: plain enums (including null members), type arrays, ``anyOf``, local
    non-cyclic ``$ref``/``$defs``, ``const``, ``required``, ``additionalProperties: false``,
    documented string ``format``, string lengths, any other ``pattern`` and a ``minItems`` of 0
    or 1.
    """
    cycle_path = find_ref_cycle(schema)
    if cycle_path is not None:
        return f"a recursive schema at {cycle_path}"
    for node, path in iter_schema_nodes(schema):
        for check, label in _ANTHROPIC_UNSUPPORTED_NODE_CONSTRUCTS:
            if check(node):
                return f"{label} at {path}"
    if count_union_or_type_array_nodes(schema) > _ANTHROPIC_MAX_UNION_OR_TYPE_ARRAY_PARAMS:
        return f"more than {_ANTHROPIC_MAX_UNION_OR_TYPE_ARRAY_PARAMS} parameters using anyOf or type arrays"
    if count_optional_properties(schema) > _ANTHROPIC_MAX_OPTIONAL_PARAMS:
        return f"more than {_ANTHROPIC_MAX_OPTIONAL_PARAMS} optional parameters"
    return None


def _openai_root_reason(schema: dict[str, Any]) -> str | None:
    """Why ``schema``'s top level is no plain object, the one root the OpenAI-shaped grammar takes, or ``None``."""
    for keyword in ("anyOf", "oneOf", "$ref"):
        if keyword in schema:
            return f"a top-level {keyword} at $"
    if "properties" not in schema or schema.get("type", "object") != "object":
        return "a top level that is no object with properties at $"
    return None


def native_representability_reason_for_provider(provider: str, schema: dict[str, Any]) -> str | None:
    """Why ``schema`` is not representable by ``provider``'s native grammar, or ``None`` if it is.

    ``anthropic`` is judged against its own documented structured-output contract
    (:func:`_anthropic_representability_reason`), since its binder carries the authored schema
    verbatim; ``openai``/``xai``/``google`` are judged by the generic native-grammar check
    (:func:`~tai42_kit.utils.data.json_schema_util.native_representability_reason`) over the
    shaped schema, ``openai``/``xai`` by the shape of its root first. The ``match`` names every
    provider :func:`_build_llm` builds, so a provider name never leaves this module. A provider with
    no native binding (and an unknown one) raises loudly — the caller gates on
    :func:`supports_native_structured_output` first.
    """
    match provider:
        case "anthropic":
            return _anthropic_representability_reason(schema)
        case "openai" | "xai":
            return _openai_root_reason(schema) or native_representability_reason(schema)
        case "google":
            return native_representability_reason(schema)
        case "mistral" | "ollama" | "huggingface":
            raise ValueError(f"provider '{provider}' has no native structured-output binding")
    raise ValueError(f"Unsupported chat model provider: '{provider}'")


def requires_leading_user_turn(provider: str) -> bool:
    """Whether ``provider`` needs an outgoing history whose first non-system message is a user turn.

    No installed provider package inserts a user turn or refuses an assistant-first history
    before sending, so a hosted provider's answer is its server's: each hosted entry is whether
    that server refuses a bare assistant-first call. ``ollama`` and ``huggingface`` serve
    the model's own chat template, which decides per model, so they answer ``True``. The
    ``match`` names every provider :func:`_build_llm` builds, and an unknown provider is refused loudly.
    """
    match provider:
        case "anthropic":
            return False
        case "openai" | "google" | "xai" | "mistral":
            return True
        case "ollama" | "huggingface":
            return True
    raise ValueError(f"Unsupported chat model provider: '{provider}'")


def cache_mark_key(provider: str) -> str | None:
    """The content-block key that marks a prompt-caching breakpoint for ``provider``, or ``None``.

    ``anthropic`` hoists a block's ``cache_control``; ``openai`` takes a block's
    ``prompt_cache_breakpoint``. Every other provider takes no per-block mark. The ``match``
    names every provider :func:`_build_llm` builds, and an unknown provider is refused loudly.
    """
    match provider:
        case "anthropic":
            return "cache_control"
        case "openai":
            return "prompt_cache_breakpoint"
        case "mistral" | "google" | "xai" | "ollama" | "huggingface":
            return None
    raise ValueError(f"Unsupported chat model provider: '{provider}'")


def system_prompt_cache_mark(provider: str) -> dict[str, Any] | None:
    """The content-block kwargs that mark ``provider``'s system prompt for caching, or ``None``.

    A provider that takes an explicit system-prompt cache breakpoint returns the
    ``system_content_kwargs`` that carry it (the block :func:`build_system_message` merges onto
    the system message); a provider that caches its prefixes with no mark, or does not cache,
    returns ``None``. The ``match`` names every provider :func:`_build_llm` builds, so a provider name never leaves
    this module and an unknown provider is refused loudly rather than silently un-marked.
    """
    match provider:
        case "anthropic":
            key = cache_mark_key(provider)
            if key is None:
                raise AssertionError
            return {key: {"type": "ephemeral"}}

        case "mistral" | "openai" | "google" | "xai" | "ollama" | "huggingface":
            return None

    raise ValueError(f"Unsupported chat model provider: '{provider}'")
