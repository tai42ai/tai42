"""A call that names its own address is sent no key of the deployment's, for every model the kit builds.

Each case builds the model from :func:`settings_for_call` over a deployment whose key is set, with the provider's key
variable set in the host's environment too, points it at a local stand-in that needs no key, invokes it once and reads
the request the stand-in received. Each provider's package is an optional extra; its cases skip visibly without it.
"""

from typing import Any

import pytest
from pydantic import SecretStr

from tai42_kit.llm import classifier, embedding, models
from tai42_kit.llm.call_settings import settings_for_call
from tai42_kit.llm.classifier import ClassifyRequest, NoulQuestion
from tai42_kit.llm.settings import ClassifierSettings, EmbeddingSettings, LLMSettings

from ._provider_stub import EMBEDDING_PROVIDERS, PROVIDERS, VENDOR_IMPORT_WARNINGS, ProviderStub, SeenRequest

# ``TypeSafeClassifier`` is marked ``@beta`` by the vendor and warns on construction.
pytestmark = [
    *VENDOR_IMPORT_WARNINGS,
    pytest.mark.filterwarnings("ignore::langchain_core._api.beta_decorator.LangChainBetaWarning"),
]

_DEPLOYMENT_KEY = "deployment-key"
_HOST_KEY = "host-key"
_CALLER_KEY = "caller-key"
# Every variable a provider's client reads its key from when it is handed none.
_HOST_KEY_VARIABLES = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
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


def _keys_seen(seen: SeenRequest) -> set[str]:
    """Which of the deployment's and the host's keys the request carried, in any header or in its path."""
    sent = [seen.path, *(value for _, value in seen.lines)]
    return {key for key in (_DEPLOYMENT_KEY, _HOST_KEY) if any(key in text for text in sent)}


def _address(targets: dict[str, tuple[str, Any, Any]], provider: str, stub: ProviderStub) -> dict[str, Any]:
    """The settings that point ``provider`` at ``stub``, with no key."""
    package, target, _ = targets[provider]
    pytest.importorskip(package)
    return {name: value for name, value in target(stub.url).items() if name != "api_key"}


def _flat_address(targets: dict[str, tuple[str, Any, Any]], provider: str, stub: ProviderStub) -> str:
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
    header = PROVIDERS[provider][2]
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
    header = PROVIDERS[provider][2]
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


# -- embedding models --------------------------------------------------------------------------------

_EMBEDDING = EmbeddingSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY))
_EMBEDDING_HTTP = [name for name, spec in EMBEDDING_PROVIDERS.items() if spec[2] is not None]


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
    header = EMBEDDING_PROVIDERS[provider][2]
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
    pytest.importorskip("langchain_huggingface")
    pytest.importorskip("sentence_transformers")
    with pytest.raises(ValueError, match=r"^huggingface: 'base_url' cannot reach the provider"):
        _embed("huggingface", {"base_url": stub.url})
    assert stub.requests == []


# -- the classifier ----------------------------------------------------------------------------------

_CLASSIFIER = ClassifierSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY))
_REQUEST = ClassifyRequest(state={"events": ["a"]}, questions={"flag": NoulQuestion(instructions="An alert?")})


@pytest.fixture
def _classifier_package(noop_monitoring: None) -> None:
    pytest.importorskip("langchain_typesafe")


def _classify(given: dict[str, Any], deployment: ClassifierSettings = _CLASSIFIER) -> Any:
    return classifier.get_classifier("typesafe", **settings_for_call("typesafe", deployment, given)).invoke(_REQUEST)


@pytest.mark.usefixtures("_classifier_package")
def test_a_classifier_call_naming_an_address_and_no_key_sends_no_key_of_the_deployment(stub: ProviderStub) -> None:
    response = _classify({"base_url": stub.url})
    assert response.answers["flag"].noul == 0.5
    assert len(stub.requests) == 1
    assert _keys_seen(stub.requests[0]) == set()


@pytest.mark.usefixtures("_classifier_package")
def test_a_classifier_callers_own_key_reaches_its_address(stub: ProviderStub) -> None:
    _classify({"base_url": stub.url, "api_key": _CALLER_KEY})
    assert stub.requests[0].headers["authorization"] == f"Bearer {_CALLER_KEY}"
    assert _keys_seen(stub.requests[0]) == set()


@pytest.mark.usefixtures("_classifier_package")
def test_a_classifier_call_naming_no_address_sends_the_deployments_key(stub: ProviderStub) -> None:
    deployment = ClassifierSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url=stub.url)
    _classify({}, deployment)
    assert _keys_seen(stub.requests[0]) == {_DEPLOYMENT_KEY}
