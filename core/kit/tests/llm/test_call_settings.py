"""A call that sets its own channel is sent no key of the deployment's, for every model the kit builds.

A channel setting is an address, a proxy, or a transport or HTTP client of the caller's. Each case builds the model from
:func:`settings_for_call` over a deployment whose key is set, with the provider's key variables set in the host's
environment too, points it at a local stand-in that needs no key (as the server, or as the proxy to the caller's
address), invokes it once and reads the request the stand-in received.
"""

import asyncio
import threading
from collections.abc import Callable, Mapping
from types import SimpleNamespace
from typing import Any

import httpx
import httpx2
import pytest
from pydantic import SecretStr

from tai42_kit.llm import call_settings, classifier, embedding, models
from tai42_kit.llm.call_settings import (
    NO_KEY,
    OWN_CHANNEL,
    DeploymentSettings,
    settings_for_call,
    settings_for_call_async,
)
from tai42_kit.llm.classifier import ClassifyRequest, ClassifyResponse, NoulAnswer, NoulQuestion
from tai42_kit.llm.settings import ClassifierSettings, EmbeddingSettings, LLMSettings

from ._provider_stub import (
    CLASSIFIER_PROVIDERS,
    EMBEDDING_PROVIDERS,
    PROVIDERS,
    VENDOR_IMPORT_WARNINGS,
    ProviderStub,
    SeenRequest,
)

# The providers' classifiers are marked ``@beta`` and warn on construction.
pytestmark = [
    *VENDOR_IMPORT_WARNINGS,
    pytest.mark.filterwarnings("ignore::langchain_core._api.beta_decorator.LangChainBetaWarning"),
    pytest.mark.usefixtures("mistral_token_count_by_length"),
]

_DEPLOYMENT_KEY = "deployment-key"
_HOST_KEY = "host-key"
_CALLER_KEY = "caller-key"
# Every variable a provider's client reads its key from when it is handed none.
_HOST_KEY_VARIABLES = (
    "OPENAI_API_KEY",
    "OPENAI_ADMIN_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "MISTRAL_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "XAI_API_KEY",
    "OLLAMA_API_KEY",
    "HF_TOKEN",
    "HUGGINGFACEHUB_API_TOKEN",
    "TYPESAFE_API_KEY",
)


@pytest.fixture(autouse=True)
def _host_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _HOST_KEY_VARIABLES:
        monkeypatch.setenv(name, _HOST_KEY)
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)


@pytest.fixture
def selected(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    """The deployment selects the test's ``provider`` for each kind of model."""
    for name in ("LLM_PROVIDER_LLM", "LLM_PROVIDER_EMBEDDING", "LLM_PROVIDER_CLASSIFIER"):
        monkeypatch.setenv(name, provider)


def _keys_seen(seen: SeenRequest) -> set[str]:
    """Which of the deployment's and the host's keys the request carried, in any header or in its path."""
    sent = [seen.path, *(value for _, value in seen.lines)]
    return {key for key in (_DEPLOYMENT_KEY, _HOST_KEY) if any(key in text for text in sent)}


def _address(targets: dict[str, tuple[Any, Any]], provider: str, stub: ProviderStub) -> dict[str, Any]:
    """The settings that point ``provider`` at ``stub``, with no key."""
    target, _ = targets[provider]
    return {name: value for name, value in target(stub.url).items() if name != "api_key"}


def _flat_address(targets: dict[str, tuple[Any, Any]], provider: str, stub: ProviderStub) -> str:
    """The stub's address as ``provider`` takes it under the flat ``base_url``."""
    return next(iter(_address(targets, provider, stub).values()))


# -- chat models -------------------------------------------------------------------------------------

_CHAT = LLMSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY))


def _chat(provider: str, given: dict[str, Any], deployment: LLMSettings = _CHAT) -> Any:
    return models.get_llm(provider, **settings_for_call(provider, deployment, given))


def _chat_address(provider: str, stub: ProviderStub) -> dict[str, Any]:
    return {"base_url": _flat_address(PROVIDERS, provider, stub)}


@pytest.mark.parametrize("provider", list(PROVIDERS))
def test_a_chat_call_naming_an_address_and_no_key_sends_no_key_of_the_deployment(
    stub: ProviderStub, provider: str
) -> None:
    answer = _chat(provider, _chat_address(provider, stub)).invoke("hello")
    assert answer.text == "hi"
    assert len(stub.requests) == 1
    assert _keys_seen(stub.requests[0]) == set()


@pytest.mark.parametrize("provider", list(PROVIDERS))
def test_a_chat_callers_own_key_reaches_its_address(stub: ProviderStub, provider: str) -> None:
    _chat(provider, {**_chat_address(provider, stub), "api_key": _CALLER_KEY}).invoke("hello")
    header = PROVIDERS[provider][1]
    assert header is not None
    assert _CALLER_KEY in stub.requests[0].headers[header[0]]
    assert _keys_seen(stub.requests[0]) == set()


# provider -> the library's own name of its key field
_CHAT_KEY_NAMES = {
    "openai": "openai_api_key",
    "anthropic": "anthropic_api_key",
    "mistral": "mistral_api_key",
    "google": "google_api_key",
    "xai": "xai_api_key",
}


@pytest.mark.parametrize(("provider", "name"), list(_CHAT_KEY_NAMES.items()))
def test_a_chat_callers_key_under_the_librarys_own_name_reaches_its_address(
    stub: ProviderStub, provider: str, name: str
) -> None:
    _chat(provider, {**_chat_address(provider, stub), name: _CALLER_KEY}).invoke("hello")
    header = PROVIDERS[provider][1]
    assert header is not None
    assert _CALLER_KEY in stub.requests[0].headers[header[0]]
    assert _keys_seen(stub.requests[0]) == set()


# provider -> the library's own name of its address field
_CHAT_ADDRESS_NAMES = {
    "openai": "openai_api_base",
    "anthropic": "anthropic_api_url",
    "mistral": "endpoint",
    "xai": "xai_api_base",
}


@pytest.mark.parametrize(("provider", "name"), list(_CHAT_ADDRESS_NAMES.items()))
def test_a_chat_address_under_the_librarys_own_name_is_sent_no_key_of_the_deployment(
    stub: ProviderStub, provider: str, name: str
) -> None:
    # The deployment's own address is set too: the caller's, under the library's name, is the one called.
    deployment = LLMSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url="http://127.0.0.1:1")
    _chat(provider, {name: _flat_address(PROVIDERS, provider, stub)}, deployment).invoke("hello")
    assert len(stub.requests) == 1
    assert _keys_seen(stub.requests[0]) == set()


@pytest.mark.usefixtures("selected")
@pytest.mark.parametrize("provider", list(PROVIDERS))
def test_a_chat_call_naming_no_address_sends_the_deployments_key(stub: ProviderStub, provider: str) -> None:
    deployment = LLMSettings(
        model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=_flat_address(PROVIDERS, provider, stub)
    )
    _chat(provider, {}, deployment).invoke("hello")
    assert _keys_seen(stub.requests[0]) == {_DEPLOYMENT_KEY}


def test_credentials_in_an_ollama_address_are_the_callers_own_key(stub: ProviderStub) -> None:
    address = _flat_address(PROVIDERS, "ollama", stub).replace("http://", "http://user:secret@")
    _chat("ollama", {"base_url": address}).invoke("hello")
    assert stub.requests[0].headers["authorization"] == "Basic dXNlcjpzZWNyZXQ="
    assert _keys_seen(stub.requests[0]) == set()


@pytest.mark.parametrize("provider", [name for name in PROVIDERS if name != "ollama"])
def test_credentials_in_another_providers_address_keep_the_host_key_off_its_key_header(
    stub: ProviderStub, provider: str
) -> None:
    # Anthropic and Google send their key in a header of its own, beside the address's credentials.
    address = _flat_address(PROVIDERS, provider, stub).replace("http://", "http://user:secret@")
    _chat(provider, {"base_url": address}).invoke("hello")
    assert stub.requests[0].headers["authorization"] == "Basic dXNlcjpzZWNyZXQ="
    assert _keys_seen(stub.requests[0]) == set()


def test_an_ollama_authorization_header_is_the_callers_own_key(stub: ProviderStub) -> None:
    given = {**_chat_address("ollama", stub), "client_kwargs": {"headers": {"Authorization": f"Bearer {_CALLER_KEY}"}}}
    _chat("ollama", given).invoke("hello")
    assert stub.requests[0].headers["authorization"] == f"Bearer {_CALLER_KEY}"
    assert _keys_seen(stub.requests[0]) == set()


def test_a_chat_address_given_inside_model_kwargs_is_refused_and_nothing_is_sent(stub: ProviderStub) -> None:
    # The chat model would move ``endpoint`` out of ``model_kwargs`` into its address, with the deployment's key.
    given = {"model_kwargs": {"endpoint": _flat_address(PROVIDERS, "mistral", stub)}}
    with pytest.raises(ValueError, match=r"^mistral: model_kwargs\['endpoint'\] cannot be given inside model_kwargs"):
        _chat("mistral", given).invoke("hello")
    assert stub.requests == []


# -- embedding models --------------------------------------------------------------------------------

_EMBEDDING = EmbeddingSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY))
_EMBEDDING_HTTP = [name for name, spec in EMBEDDING_PROVIDERS.items() if spec[1] is not None]


def _embed(provider: str, given: dict[str, Any], deployment: EmbeddingSettings = _EMBEDDING) -> Any:
    return embedding.get_embedding(provider, **settings_for_call(provider, deployment, given))


def _embedding_address(provider: str, stub: ProviderStub) -> dict[str, Any]:
    return {"base_url": _flat_address(EMBEDDING_PROVIDERS, provider, stub)}


@pytest.mark.parametrize("provider", _EMBEDDING_HTTP)
def test_an_embedding_call_naming_an_address_and_no_key_sends_no_key_of_the_deployment(
    stub: ProviderStub, provider: str
) -> None:
    assert _embed(provider, _embedding_address(provider, stub)).embed_query("hello") == [0.1, 0.2]
    assert len(stub.requests) == 1
    assert _keys_seen(stub.requests[0]) == set()


@pytest.mark.parametrize("provider", _EMBEDDING_HTTP)
def test_an_embedding_callers_own_key_reaches_its_address(stub: ProviderStub, provider: str) -> None:
    _embed(provider, {**_embedding_address(provider, stub), "api_key": _CALLER_KEY}).embed_query("hello")
    header = EMBEDDING_PROVIDERS[provider][1]
    assert header is not None
    assert _CALLER_KEY in stub.requests[0].headers[header[0]]
    assert _keys_seen(stub.requests[0]) == set()


# provider -> the library's own name of its address field
_EMBEDDING_ADDRESS_NAMES = {"openai": "openai_api_base", "mistral": "endpoint"}


@pytest.mark.parametrize(("provider", "name"), list(_EMBEDDING_ADDRESS_NAMES.items()))
def test_an_embedding_address_under_the_librarys_own_name_is_sent_no_key_of_the_deployment(
    stub: ProviderStub, provider: str, name: str
) -> None:
    deployment = EmbeddingSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url="http://127.0.0.1:1")
    _embed(provider, {name: _flat_address(EMBEDDING_PROVIDERS, provider, stub)}, deployment).embed_query("hello")
    assert len(stub.requests) == 1
    assert _keys_seen(stub.requests[0]) == set()


@pytest.mark.usefixtures("selected")
@pytest.mark.parametrize("provider", _EMBEDDING_HTTP)
def test_an_embedding_call_naming_no_address_sends_the_deployments_key(stub: ProviderStub, provider: str) -> None:
    deployment = EmbeddingSettings(
        model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=_flat_address(EMBEDDING_PROVIDERS, provider, stub)
    )
    _embed(provider, {}, deployment).embed_query("hello")
    assert _keys_seen(stub.requests[0]) == {_DEPLOYMENT_KEY}


def test_credentials_in_an_ollama_embedding_address_are_the_callers_own_key(stub: ProviderStub) -> None:
    address = _flat_address(EMBEDDING_PROVIDERS, "ollama", stub).replace("http://", "http://user:secret@")
    _embed("ollama", {"base_url": address}).embed_query("hello")
    assert stub.requests[0].headers["authorization"] == "Basic dXNlcjpzZWNyZXQ="
    assert _keys_seen(stub.requests[0]) == set()


def test_a_huggingface_embedding_address_is_still_refused_at_build(stub: ProviderStub) -> None:
    with pytest.raises(ValueError, match=r"^huggingface: 'base_url' cannot reach the provider"):
        _embed("huggingface", {"base_url": stub.url})
    assert stub.requests == []


# -- the classifier ----------------------------------------------------------------------------------

_CLASSIFIER = ClassifierSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY))
_REQUEST = ClassifyRequest(state={"events": ["a"]}, questions={"flag": NoulQuestion(instructions="An alert?")})


def _classify(
    given: dict[str, Any], deployment: ClassifierSettings = _CLASSIFIER, provider: str = "typesafe"
) -> ClassifyResponse:
    return classifier.get_classifier(provider, **settings_for_call(provider, deployment, given)).invoke(_REQUEST)


@pytest.mark.usefixtures("noop_monitoring", "selected")
@pytest.mark.parametrize("provider", list(CLASSIFIER_PROVIDERS))
def test_a_classifier_call_naming_an_address_and_no_key_sends_no_key_of_the_deployment(
    stub: ProviderStub, provider: str
) -> None:
    response = _classify(_address(CLASSIFIER_PROVIDERS, provider, stub), provider=provider)
    assert response.answers["flag"] == NoulAnswer(type="noul", noul=0.5)
    assert len(stub.requests) == 1
    assert _keys_seen(stub.requests[0]) == set()


@pytest.mark.usefixtures("noop_monitoring", "selected")
@pytest.mark.parametrize("provider", list(CLASSIFIER_PROVIDERS))
def test_a_classifier_callers_own_key_reaches_its_address(stub: ProviderStub, provider: str) -> None:
    _classify({**_address(CLASSIFIER_PROVIDERS, provider, stub), "api_key": _CALLER_KEY}, provider=provider)
    header = CLASSIFIER_PROVIDERS[provider][1]
    assert header is not None
    assert _CALLER_KEY in stub.requests[0].headers[header[0]]
    assert _keys_seen(stub.requests[0]) == set()


@pytest.mark.usefixtures("noop_monitoring", "selected")
@pytest.mark.parametrize("provider", list(CLASSIFIER_PROVIDERS))
def test_a_classifier_call_naming_no_address_sends_the_deployments_key(stub: ProviderStub, provider: str) -> None:
    address = _flat_address(CLASSIFIER_PROVIDERS, provider, stub)
    deployment = ClassifierSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=address)
    _classify({}, deployment, provider)
    assert _keys_seen(stub.requests[0]) == {_DEPLOYMENT_KEY}


# -- a null or empty key or address is none ----------------------------------------------------------

_BLANKS = [pytest.param(None, id="null"), pytest.param("", id="empty")]


def _cases(names: dict[str, list[str]]) -> list[Any]:
    return [
        pytest.param(provider, name, blank, id=f"{provider}-{name}-{blank_id}")
        for provider, provider_names in names.items()
        for name in provider_names
        for blank, blank_id in ((None, "null"), ("", "empty"))
    ]


# provider -> every name a test gives its key under
_CHAT_KEYS = {
    provider: ["api_key", *([_CHAT_KEY_NAMES[provider]] if provider in _CHAT_KEY_NAMES else [])]
    for provider in PROVIDERS
}
# provider -> every name a test gives its address under
_CHAT_ADDRESSES = {
    provider: ["base_url", *([_CHAT_ADDRESS_NAMES[provider]] if provider in _CHAT_ADDRESS_NAMES else [])]
    for provider in PROVIDERS
}


@pytest.mark.parametrize(("provider", "name", "blank"), _cases(_CHAT_KEYS))
def test_a_chat_address_with_a_blank_key_sends_no_key_of_the_deployment(
    stub: ProviderStub, provider: str, name: str, blank: str | None
) -> None:
    answer = _chat(provider, {**_chat_address(provider, stub), name: blank}).invoke("hello")
    assert answer.text == "hi"
    assert _keys_seen(stub.requests[0]) == set()


@pytest.mark.usefixtures("selected")
@pytest.mark.parametrize(("provider", "name", "blank"), _cases(_CHAT_ADDRESSES))
def test_a_blank_chat_address_is_no_address(stub: ProviderStub, provider: str, name: str, blank: str | None) -> None:
    deployment = LLMSettings(
        model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=_flat_address(PROVIDERS, provider, stub)
    )
    _chat(provider, {name: blank}, deployment).invoke("hello")
    assert _keys_seen(stub.requests[0]) == {_DEPLOYMENT_KEY}


@pytest.mark.parametrize("container", ["client_kwargs", "sync_client_kwargs"])
@pytest.mark.parametrize("blank", _BLANKS)
def test_a_blank_ollama_authorization_header_is_no_key(stub: ProviderStub, container: str, blank: str | None) -> None:
    given = {**_chat_address("ollama", stub), container: {"headers": {"Authorization": blank}}}
    _chat("ollama", given).invoke("hello")
    assert _keys_seen(stub.requests[0]) == set()


def test_an_ollama_address_with_no_user_name_carries_no_key(stub: ProviderStub) -> None:
    # The library sends no credentials for an address whose user name is empty.
    address = _flat_address(PROVIDERS, "ollama", stub).replace("http://", "http://:secret@")
    _chat("ollama", {"base_url": address}).invoke("hello")
    assert _keys_seen(stub.requests[0]) == set()


def test_an_ollama_address_with_a_user_name_and_no_password_is_the_callers_own_key(stub: ProviderStub) -> None:
    address = _flat_address(PROVIDERS, "ollama", stub).replace("http://", "http://user:@")
    _chat("ollama", {"base_url": address}).invoke("hello")
    assert stub.requests[0].headers["authorization"] == "Basic dXNlcjo="
    assert _keys_seen(stub.requests[0]) == set()


def test_an_ollama_override_of_the_headers_keeps_the_key_its_client_is_given(stub: ProviderStub) -> None:
    given = {**_chat_address("ollama", stub), "sync_client_kwargs": {"headers": {"x-trace": "t"}}}
    _chat("ollama", given).invoke("hello")
    assert _keys_seen(stub.requests[0]) == set()
    assert stub.requests[0].headers["x-trace"] == "t"


@pytest.mark.parametrize("container", ["sync_client_kwargs", "async_client_kwargs"])
@pytest.mark.parametrize("model", ["chat", "embedding"])
def test_an_ollama_override_of_the_headers_keeps_the_address_credentials(
    stub: ProviderStub, model: str, container: str
) -> None:
    targets = PROVIDERS if model == "chat" else EMBEDDING_PROVIDERS
    address = _flat_address(targets, "ollama", stub).replace("http://", "http://user:secret@")
    given = {"base_url": address, container: {"headers": {"x-trace": "t"}}}
    if model == "chat":
        built = _chat("ollama", given)
        built.invoke("hello")
        asyncio.run(built.ainvoke("hello"))
    else:
        built = _embed("ollama", given)
        built.embed_documents(["hello"])
        asyncio.run(built.aembed_documents(["hello"]))
    assert len(stub.requests) == 2
    assert [seen.headers["authorization"] for seen in stub.requests] == ["Basic dXNlcjpzZWNyZXQ="] * 2
    assert [_keys_seen(seen) for seen in stub.requests] == [set(), set()]
    overridden = 0 if container == "sync_client_kwargs" else 1
    assert stub.requests[overridden].headers["x-trace"] == "t"


# provider -> every name a test gives its key under
_EMBEDDING_KEYS = {
    "openai": ["api_key", "openai_api_key"],
    "mistral": ["api_key", "mistral_api_key"],
    "google": ["api_key", "google_api_key"],
    "ollama": ["api_key"],
}
# provider -> every name a test gives its address under
_EMBEDDING_ADDRESSES = {
    "openai": ["base_url", "openai_api_base"],
    "mistral": ["base_url", "endpoint"],
    "google": ["base_url"],
    "ollama": ["base_url"],
}


def _embed_async(provider: str, given: dict[str, Any], deployment: EmbeddingSettings = _EMBEDDING) -> Any:
    """The vectors of one text through the async call the tools make."""
    return asyncio.run(_embed(provider, given, deployment).aembed_documents(["hello"]))


@pytest.mark.parametrize(("provider", "name", "blank"), _cases(_EMBEDDING_KEYS))
def test_an_embedding_address_with_a_blank_key_sends_no_key_of_the_deployment(
    stub: ProviderStub, provider: str, name: str, blank: str | None
) -> None:
    assert _embed_async(provider, {**_embedding_address(provider, stub), name: blank}) == [[0.1, 0.2]]
    assert _keys_seen(stub.requests[0]) == set()


@pytest.mark.usefixtures("selected")
@pytest.mark.parametrize(("provider", "name", "blank"), _cases(_EMBEDDING_ADDRESSES))
def test_a_blank_embedding_address_is_no_address(
    stub: ProviderStub, provider: str, name: str, blank: str | None
) -> None:
    deployment = EmbeddingSettings(
        model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=_flat_address(EMBEDDING_PROVIDERS, provider, stub)
    )
    _embed_async(provider, {name: blank}, deployment)
    assert _keys_seen(stub.requests[0]) == {_DEPLOYMENT_KEY}


@pytest.mark.usefixtures("noop_monitoring")
@pytest.mark.parametrize("blank", _BLANKS)
def test_a_classifier_address_with_a_blank_key_sends_no_key_of_the_deployment(
    stub: ProviderStub, blank: str | None
) -> None:
    _classify({"base_url": stub.url, "api_key": blank})
    assert _keys_seen(stub.requests[0]) == set()


@pytest.mark.usefixtures("noop_monitoring")
@pytest.mark.parametrize("blank", _BLANKS)
def test_a_blank_classifier_address_is_no_address(stub: ProviderStub, blank: str | None) -> None:
    deployment = ClassifierSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=stub.url)
    _classify({"base_url": blank}, deployment)
    assert _keys_seen(stub.requests[0]) == {_DEPLOYMENT_KEY}


# -- every channel setting, not the address alone --------------------------------------------------------

_DEPLOYMENT_ADDRESS = "http://deployment.invalid"
# The caller's own address: the stand-in, as the caller's proxy, receives the request for it in absolute form.
_CALLER_ADDRESS = "http://caller.invalid"
_CALLER_CHANNEL = "caller-channel"
# The channel settings that hold a container of HTTP-client options.
_CONTAINERS = frozenset({"client_args", "client_kwargs", "sync_client_kwargs", "async_client_kwargs"})

# provider -> every setting that decides where its chat model's request goes
_CHAT_CHANNEL = {
    "openai": ["base_url", "openai_api_base", "openai_proxy", "http_client", "http_async_client"],
    "anthropic": ["base_url", "anthropic_api_url", "anthropic_proxy"],
    "mistral": ["base_url", "endpoint", "client", "async_client"],
    "google": ["base_url", "client_options", "client_args"],
    "xai": ["base_url", "xai_api_base", "http_client", "http_async_client"],
    "ollama": ["base_url", "client_kwargs", "sync_client_kwargs", "async_client_kwargs"],
    "huggingface": ["base_url"],
}
# provider -> every setting that decides where its embedding model's request goes
_EMBEDDING_CHANNEL = {
    "openai": ["base_url", "openai_api_base", "openai_proxy", "http_client", "http_async_client"],
    "mistral": ["base_url", "endpoint", "client", "async_client"],
    "google": ["base_url", "client_args"],
    "ollama": ["base_url", "client_kwargs", "sync_client_kwargs", "async_client_kwargs"],
}
# provider -> every setting that decides where its classifier's request goes
_CLASSIFIER_CHANNEL = {
    "typesafe": ["base_url", "client", "async_client"],
    "openai": ["base_url", "http_client", "http_async_client"],
    "google": ["base_url", "client"],
}


def _channel_cases() -> list[Any]:
    kinds = (
        (LLMSettings, _CHAT_CHANNEL),
        (EmbeddingSettings, _EMBEDDING_CHANNEL),
        (ClassifierSettings, _CLASSIFIER_CHANNEL),
    )
    return [
        pytest.param(settings, provider, name, id=f"{settings.__name__}-{provider}-{name}")
        for settings, channel in kinds
        for provider, names in channel.items()
        for name in names
    ]


@pytest.mark.parametrize(("settings", "provider", "name"), _channel_cases())
def test_a_call_setting_any_channel_setting_takes_no_address_or_key_of_the_deployment(
    settings: type[LLMSettings | EmbeddingSettings | ClassifierSettings], provider: str, name: str
) -> None:
    deployment = settings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=_DEPLOYMENT_ADDRESS)
    value = {"proxy": _CALLER_CHANNEL} if name in _CONTAINERS else _CALLER_CHANNEL
    built = settings_for_call(provider, deployment, {name: value})
    assert built[name] == value
    assert built["api_key"] == NO_KEY
    assert _DEPLOYMENT_ADDRESS not in built.values()


@pytest.mark.usefixtures("selected")
@pytest.mark.parametrize("provider", list(_CHAT_CHANNEL))
def test_a_client_setting_that_moves_no_request_keeps_the_deployments_address_and_key(provider: str) -> None:
    deployment = LLMSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=_DEPLOYMENT_ADDRESS)
    built = settings_for_call(provider, deployment, {"timeout": 5})
    assert built["base_url"] == _DEPLOYMENT_ADDRESS
    assert built["api_key"] == SecretStr(_DEPLOYMENT_KEY)


# What a proxy setting holds, given the stand-in's address: the address itself, a container of HTTP-client options,
# or a client object built with the proxy.
type _Proxy = Callable[[str], Any]


def _container(url: str) -> dict[str, Any]:
    return {"proxy": url}


def _client(url: str) -> httpx.Client:
    return httpx.Client(proxy=url)


def _async_client(url: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(proxy=url)


def _mistral_client(url: str) -> httpx.Client:
    # The library sends to its client's own base URL when it is given a client.
    return httpx.Client(base_url=f"{_CALLER_ADDRESS}/v1", proxy=url)


def _mistral_async_client(url: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=f"{_CALLER_ADDRESS}/v1", proxy=url)


def _address_as(url: str) -> str:
    return url


# provider -> (the setting, what it holds, whether the async call uses it, the caller's own address or None where
# the setting carries it) for each proxy setting of its chat model
_CHAT_PROXIES: list[tuple[str, str, _Proxy, bool, str | None]] = [
    ("openai", "openai_proxy", _address_as, False, f"{_CALLER_ADDRESS}/v1"),
    ("openai", "http_client", _client, False, f"{_CALLER_ADDRESS}/v1"),
    ("openai", "http_async_client", _async_client, True, f"{_CALLER_ADDRESS}/v1"),
    ("anthropic", "anthropic_proxy", _address_as, False, _CALLER_ADDRESS),
    ("mistral", "client", _mistral_client, False, None),
    ("mistral", "async_client", _mistral_async_client, True, None),
    ("google", "client_args", _container, False, _CALLER_ADDRESS),
    ("xai", "http_client", _client, False, f"{_CALLER_ADDRESS}/v1"),
    ("xai", "http_async_client", _async_client, True, f"{_CALLER_ADDRESS}/v1"),
    ("ollama", "client_kwargs", _container, False, _CALLER_ADDRESS),
    ("ollama", "sync_client_kwargs", _container, False, _CALLER_ADDRESS),
    ("ollama", "async_client_kwargs", _container, True, _CALLER_ADDRESS),
]


def _proxied(setting: str, proxy: _Proxy, address: str | None, stub: ProviderStub) -> dict[str, Any]:
    return {setting: proxy(stub.url), **({"base_url": address} if address is not None else {})}


def _assert_proxied_with_no_key(stub: ProviderStub) -> None:
    assert len(stub.requests) == 1
    assert stub.requests[0].path.startswith(_CALLER_ADDRESS)
    assert _keys_seen(stub.requests[0]) == set()


@pytest.mark.parametrize(
    ("provider", "setting", "proxy", "is_async", "address"),
    [pytest.param(*case, id=f"{case[0]}-{case[1]}") for case in _CHAT_PROXIES],
)
def test_a_chat_call_through_its_own_proxy_sends_no_key_of_the_deployment(
    stub: ProviderStub, provider: str, setting: str, proxy: _Proxy, is_async: bool, address: str | None
) -> None:
    deployment = LLMSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=_DEPLOYMENT_ADDRESS)
    built = _chat(provider, _proxied(setting, proxy, address, stub), deployment)
    answer = asyncio.run(built.ainvoke("hello")) if is_async else built.invoke("hello")
    assert answer.text == "hi"
    _assert_proxied_with_no_key(stub)


# provider -> (as for the chat models) for each proxy setting of its embedding model
_EMBEDDING_PROXIES: list[tuple[str, str, _Proxy, bool, str | None]] = [
    ("openai", "openai_proxy", _address_as, False, f"{_CALLER_ADDRESS}/v1"),
    ("openai", "http_client", _client, False, f"{_CALLER_ADDRESS}/v1"),
    ("openai", "http_async_client", _async_client, True, f"{_CALLER_ADDRESS}/v1"),
    ("mistral", "client", _mistral_client, False, None),
    ("mistral", "async_client", _mistral_async_client, True, None),
    ("google", "client_args", _container, False, _CALLER_ADDRESS),
    ("ollama", "client_kwargs", _container, False, _CALLER_ADDRESS),
    ("ollama", "sync_client_kwargs", _container, False, _CALLER_ADDRESS),
    ("ollama", "async_client_kwargs", _container, True, _CALLER_ADDRESS),
]


@pytest.mark.parametrize(
    ("provider", "setting", "proxy", "is_async", "address"),
    [pytest.param(*case, id=f"{case[0]}-{case[1]}") for case in _EMBEDDING_PROXIES],
)
def test_an_embedding_call_through_its_own_proxy_sends_no_key_of_the_deployment(
    stub: ProviderStub, provider: str, setting: str, proxy: _Proxy, is_async: bool, address: str | None
) -> None:
    deployment = EmbeddingSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=_DEPLOYMENT_ADDRESS)
    built = _embed(provider, _proxied(setting, proxy, address, stub), deployment)
    vectors = asyncio.run(built.aembed_documents(["hello"])) if is_async else built.embed_documents(["hello"])
    assert vectors == [[0.1, 0.2]]
    _assert_proxied_with_no_key(stub)


def _classifier_client(url: str) -> httpx2.Client:
    return httpx2.Client(proxy=url)


def _classifier_async_client(url: str) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(proxy=url)


@pytest.mark.usefixtures("noop_monitoring")
@pytest.mark.parametrize(
    ("setting", "proxy", "is_async"),
    [("client", _classifier_client, False), ("async_client", _classifier_async_client, True)],
)
def test_a_classifier_call_through_its_own_proxy_sends_no_key_of_the_deployment(
    stub: ProviderStub, setting: str, proxy: _Proxy, is_async: bool
) -> None:
    deployment = ClassifierSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=_DEPLOYMENT_ADDRESS)
    given = _proxied(setting, proxy, _CALLER_ADDRESS, stub)
    built = classifier.get_classifier("typesafe", **settings_for_call("typesafe", deployment, given))
    response: Any = asyncio.run(built.ainvoke(_REQUEST)) if is_async else built.invoke(_REQUEST)
    assert response.answers["flag"].noul == 0.5
    _assert_proxied_with_no_key(stub)


# -- google's Vertex mode -------------------------------------------------------------------------------

_VERTEX_REFUSED = r"^google: a call on its own channel cannot run in Vertex mode"


@pytest.mark.parametrize("settings", [LLMSettings, EmbeddingSettings])
@pytest.mark.parametrize("vertex", [{"vertexai": True}, {"project": "p"}], ids=["vertexai", "project"])
def test_a_google_call_on_its_own_channel_in_vertex_mode_is_refused(
    settings: type[LLMSettings | EmbeddingSettings], vertex: dict[str, Any]
) -> None:
    deployment = settings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY))
    with pytest.raises(ValueError, match=_VERTEX_REFUSED):
        settings_for_call("google", deployment, {"base_url": _CALLER_ADDRESS, **vertex})


@pytest.mark.parametrize("settings", [LLMSettings, EmbeddingSettings])
def test_a_google_call_on_its_own_channel_under_the_hosts_vertex_mode_is_refused(
    monkeypatch: pytest.MonkeyPatch, settings: type[LLMSettings | EmbeddingSettings]
) -> None:
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    deployment = settings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY))
    with pytest.raises(ValueError, match=_VERTEX_REFUSED):
        settings_for_call("google", deployment, {"base_url": _CALLER_ADDRESS})


def test_a_google_call_turning_vertex_mode_off_under_the_hosts_vertex_mode_sends_the_stand_in(
    monkeypatch: pytest.MonkeyPatch, stub: ProviderStub
) -> None:
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    _chat("google", {"base_url": stub.url, "vertexai": False}).invoke("hello")
    assert stub.requests[0].headers["x-goog-api-key"] == NO_KEY
    assert _keys_seen(stub.requests[0]) == set()


# -- a provider the deployment does not select ----------------------------------------------------------

_OTHER_PROVIDERS = [
    pytest.param(LLMSettings, "anthropic", id="chat"),
    pytest.param(EmbeddingSettings, "mistral", id="embedding"),
]


@pytest.mark.parametrize("given", [{}, {"timeout": 5}], ids=["nothing", "a setting"])
@pytest.mark.parametrize(("settings", "provider"), _OTHER_PROVIDERS)
def test_a_call_naming_a_provider_the_deployment_does_not_select_carries_neither_its_address_nor_its_key(
    settings: type[LLMSettings | EmbeddingSettings], provider: str, given: dict[str, Any]
) -> None:
    deployment = settings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=_DEPLOYMENT_ADDRESS)
    assert settings_for_call(provider, deployment, given) == {"model": "m", **given}


def test_a_classifier_call_naming_a_provider_the_deployment_does_not_select_carries_neither(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_PROVIDER_CLASSIFIER", "another")
    deployment = ClassifierSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=_DEPLOYMENT_ADDRESS)
    assert settings_for_call("typesafe", deployment, {}) == {"model": "m"}


# -- a call's setting under another name of the same field ------------------------------------------------

# (kind of settings, provider, the deployment's setting, the call's name of the same field)
_OTHER_NAMES: list[Any] = [
    pytest.param(LLMSettings, "google", {"max_tokens": 100}, {"max_output_tokens": 9}, id="google-max_output_tokens"),
    pytest.param(LLMSettings, "openai", {"max_tokens": 100}, {"max_completion_tokens": 9}, id="openai-max_tokens"),
    pytest.param(LLMSettings, "openai", {"timeout": 100}, {"request_timeout": 9}, id="openai-request_timeout"),
    pytest.param(LLMSettings, "anthropic", {"max_tokens": 100}, {"max_tokens_to_sample": 9}, id="anthropic-max_tokens"),
    pytest.param(LLMSettings, "ollama", {"max_tokens": 100}, {"num_predict": 9}, id="ollama-num_predict"),
    pytest.param(LLMSettings, "ollama", {"reasoning_effort": "low"}, {"reasoning": "high"}, id="ollama-reasoning"),
    pytest.param(EmbeddingSettings, "openai", {"timeout": 100}, {"request_timeout": 9}, id="embedding-request_timeout"),
    pytest.param(LLMSettings, "openai", {"max_tokens": 100}, {"model_kwargs": {"max_tokens": 9}}, id="in-model_kwargs"),
]


@pytest.mark.parametrize(("settings", "provider", "configured", "given"), _OTHER_NAMES)
def test_a_deployment_setting_gives_way_to_the_calls_own_under_another_name(
    settings: type[LLMSettings | EmbeddingSettings], provider: str, configured: dict[str, Any], given: dict[str, Any]
) -> None:
    deployment = settings(model="m", **configured)
    assert settings_for_call(provider, deployment, given) == {"model": "m", **given}


def test_a_deployments_extra_parameter_gives_way_to_the_calls_own() -> None:
    deployment = EmbeddingSettings(model="m", model_kwargs={"dimensions": 512, "user": "u-1"})
    built = settings_for_call("openai", deployment, {"dimensions": 256})
    assert built == {"model": "m", "dimensions": 256, "model_kwargs": {"user": "u-1"}}


def test_a_google_calls_own_output_limit_is_the_one_sent(stub: ProviderStub) -> None:
    deployment = LLMSettings(model="m", max_tokens=100)
    given = {"base_url": stub.url, "api_key": _CALLER_KEY, "max_output_tokens": 9}
    _chat("google", given, deployment).invoke("hello")
    assert stub.requests[0].body["generationConfig"]["maxOutputTokens"] == 9


# -- off the event loop -----------------------------------------------------------------------------------


async def test_the_settings_of_a_call_are_read_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    threads: list[threading.Thread] = []

    def read(provider: str, selected: str, deployment: DeploymentSettings, given: Mapping[str, Any]) -> dict[str, Any]:
        threads.append(threading.current_thread())
        return {"model": provider, **given}

    monkeypatch.setattr(call_settings, "_merged", read)
    assert await settings_for_call_async("openai", _CHAT, {"temperature": 0.1}) == {
        "model": "openai",
        "temperature": 0.1,
    }
    [thread] = threads
    assert thread is not threading.current_thread()


async def test_a_provider_switch_while_the_merge_waits_for_its_thread_gives_the_call_no_key_of_the_old_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call names ``anthropic`` under a deployment that selects ``openai``; the deployment switches to
    ``anthropic`` while the merge waits for its thread. The key belongs to the deployment the call was made under.
    """
    from tai42_kit.settings import reset_all_settings

    def select(provider: str) -> None:
        monkeypatch.setenv("LLM_PROVIDER_LLM", provider)
        reset_all_settings()

    hop = asyncio.to_thread

    async def switching_hop(function: Callable[..., Any], *args: Any) -> Any:
        select("anthropic")
        return await hop(function, *args)

    select("openai")
    monkeypatch.setattr(call_settings, "asyncio", SimpleNamespace(to_thread=switching_hop))
    merged = await settings_for_call_async("anthropic", _CHAT, {})
    assert "api_key" not in merged


# -- the deployment's extra parameters stay with its own address ------------------------------------------


def test_a_call_to_its_own_address_carries_no_extra_parameter_of_the_deployment() -> None:
    deployment = EmbeddingSettings(model="m", model_kwargs={"user": "u-1"})
    given = {"base_url": _CALLER_ADDRESS, "api_key": _CALLER_KEY}
    assert settings_for_call("openai", deployment, given) == {"model": "m", **given, OWN_CHANNEL: True}
    own = {**given, "model_kwargs": {"user": "u-2"}}
    assert settings_for_call("openai", deployment, own) == {"model": "m", **own, OWN_CHANNEL: True}


# -- an Ollama key given for one of its two clients -------------------------------------------------------

_CLIENTS = ("sync_client_kwargs", "async_client_kwargs")


def _ollama_answers(model: str, given: dict[str, Any]) -> None:
    """One call through the sync client, then one through the async client."""
    if model == "chat":
        built = _chat("ollama", given)
        built.invoke("hello")
        asyncio.run(built.ainvoke("hello"))
    else:
        built = _embed("ollama", given)
        built.embed_documents(["hello"])
        asyncio.run(built.aembed_documents(["hello"]))


@pytest.mark.parametrize("keyed", _CLIENTS)
@pytest.mark.parametrize("model", ["chat", "embedding"])
def test_an_ollama_client_given_no_key_sends_the_stand_in_beside_the_one_given_a_key(
    stub: ProviderStub, model: str, keyed: str
) -> None:
    header = {"headers": {"Authorization": f"Bearer {_CALLER_KEY}"}}
    _ollama_answers(model, {"base_url": stub.url, keyed: header})
    expected = [f"Bearer {_CALLER_KEY if client == keyed else NO_KEY}" for client in _CLIENTS]
    assert [seen.headers["authorization"] for seen in stub.requests] == expected


@pytest.mark.parametrize("model", ["chat", "embedding"])
def test_an_ollama_override_of_the_headers_without_the_shared_key_sends_the_stand_in(
    stub: ProviderStub, model: str
) -> None:
    given = {
        "base_url": stub.url,
        "client_kwargs": {"headers": {"Authorization": f"Bearer {_CALLER_KEY}"}},
        "async_client_kwargs": {"headers": {"x-trace": "t"}},
    }
    _ollama_answers(model, given)
    assert [seen.headers["authorization"] for seen in stub.requests] == [f"Bearer {_CALLER_KEY}", f"Bearer {NO_KEY}"]
