"""The headers the host's environment sets for a provider's client go to the deployment's own address alone.

They are its custom headers and, of OpenAI's client, the organization and the project.

The clients of some providers read such a variable when they are made. Each case builds the model through
:func:`settings_for_call`, points it at a local stand-in and reads the headers the stand-in received.
"""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from tai42_kit.llm import classifier, embedding, models
from tai42_kit.llm._provider_build import Connection, ProviderBuild
from tai42_kit.llm.call_settings import NO_KEY, OWN_CHANNEL, settings_for_call
from tai42_kit.llm.classifier import ClassifyRequest, NoulAnswer, NoulQuestion
from tai42_kit.llm.settings import ClassifierSettings, EmbeddingSettings, LLMSettings

from ._provider_stub import (
    CLASSIFIER_PROVIDERS,
    EMBEDDING_PROVIDERS,
    PROVIDERS,
    VENDOR_IMPORT_WARNINGS,
    ProviderStub,
    SeenRequest,
)

pytestmark = [
    *VENDOR_IMPORT_WARNINGS,
    pytest.mark.filterwarnings("ignore::langchain_core._api.beta_decorator.LangChainBetaWarning"),
    pytest.mark.usefixtures("mistral_token_count_by_length"),
]

_HOST_HEADER = "x-gateway-token"
_HOST_VALUE = "host-secret"
_CALLER_KEY = "caller-key"
_CALLER_ADDRESS = "http://caller.invalid"
_VARIABLES = ("OPENAI_CUSTOM_HEADERS", "ANTHROPIC_CUSTOM_HEADERS")
# Each account id OpenAI's client reads: the header it is sent in, by the variable the host sets it with.
_ID_HEADERS = {"OPENAI_ORG_ID": "openai-organization", "OPENAI_PROJECT_ID": "openai-project"}
_HOST_IDS = {"openai-organization": "host-organization", "openai-project": "host-project"}
_QUESTIONS = ClassifyRequest(state={"events": ["a"]}, questions={"flag": NoulQuestion(instructions="An alert?")})

_WAYS = [pytest.param(False, id="sync"), pytest.param(True, id="async")]
_EMBEDDING_HTTP = [name for name, spec in EMBEDDING_PROVIDERS.items() if spec[1] is not None]
# The chat models over a client that reads a host's headers, on each of the calls they make.
_READING_CHATS = [
    pytest.param("openai", {}, id="openai"),
    pytest.param("openai", {"use_responses_api": True}, id="openai-responses"),
    pytest.param("xai", {}, id="xai"),
    pytest.param("xai", {"use_responses_api": True}, id="xai-responses"),
    pytest.param("anthropic", {}, id="anthropic"),
]
# The chat models over OpenAI's client, on each of the calls they make.
_OPENAI_CLIENT_CHATS = [case for case in _READING_CHATS if case.values[0] != "anthropic"]
_OTHER_CHATS = [pytest.param(name, {}, id=name) for name in ("mistral", "google", "ollama", "huggingface")]


@pytest.fixture(autouse=True)
def _host_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _VARIABLES:
        monkeypatch.setenv(name, f"X-Gateway-Token: {_HOST_VALUE}")
    for name, header in _ID_HEADERS.items():
        monkeypatch.setenv(name, _HOST_IDS[header])
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)


def _ids(seen: SeenRequest) -> dict[str, str]:
    """The account ids ``seen`` carries, by header."""
    return {header: seen.headers[header] for header in _HOST_IDS if header in seen.headers}


def _address(targets: dict[str, tuple[Any, Any]], provider: str, stub: ProviderStub) -> str:
    settings = targets[provider][0](stub.url)
    return next(value for name, value in settings.items() if name != "api_key")


def _key_header(provider: str) -> str:
    """The header ``provider``'s chat model sends its key in."""
    credential = PROVIDERS[provider][1]
    assert credential is not None
    return credential[0]


def _chat(provider: str, given: dict[str, Any], deployment: LLMSettings | None = None) -> Any:
    return models.get_llm(provider, **settings_for_call(provider, deployment or LLMSettings(model="m"), given))


def _embed(provider: str, given: dict[str, Any], deployment: EmbeddingSettings | None = None) -> Any:
    settings = settings_for_call(provider, deployment or EmbeddingSettings(model="m"), given)
    return embedding.get_embedding(provider, **settings)


def _classifier(provider: str, given: dict[str, Any], deployment: ClassifierSettings | None = None) -> Any:
    settings = settings_for_call(provider, deployment or ClassifierSettings(model="m"), given)
    return classifier.get_classifier(provider, **settings)


def _ask(chat: Any, *, is_async: bool) -> None:
    answer = asyncio.run(chat.ainvoke("hello")) if is_async else chat.invoke("hello")
    assert answer.text == "hi"


def _vectors(model: Any, *, is_async: bool) -> None:
    vectors = asyncio.run(model.aembed_documents(["hello"])) if is_async else model.embed_documents(["hello"])
    assert vectors == [[0.1, 0.2]]


def _judge(judge: Any, *, is_async: bool) -> None:
    response = asyncio.run(judge.ainvoke(_QUESTIONS)) if is_async else judge.invoke(_QUESTIONS)
    assert response.answers == {"flag": NoulAnswer(type="noul", noul=0.5)}


async def _caller_key() -> str:
    return _CALLER_KEY


@pytest.mark.parametrize("is_async", _WAYS)
@pytest.mark.parametrize(("provider", "more"), [*_READING_CHATS, *_OTHER_CHATS])
def test_a_chat_call_to_its_own_address_carries_no_custom_header_of_the_host(
    stub: ProviderStub, provider: str, more: dict[str, Any], is_async: bool
) -> None:
    _ask(_chat(provider, {"base_url": _address(PROVIDERS, provider, stub), **more}), is_async=is_async)
    [seen] = stub.requests
    assert _HOST_VALUE not in seen.headers.values()
    assert NO_KEY in seen.headers[_key_header(provider)]


@pytest.mark.parametrize("is_async", _WAYS)
@pytest.mark.parametrize("provider", _EMBEDDING_HTTP)
def test_an_embedding_call_to_its_own_address_carries_no_custom_header_of_the_host(
    stub: ProviderStub, provider: str, is_async: bool
) -> None:
    _vectors(_embed(provider, {"base_url": _address(EMBEDDING_PROVIDERS, provider, stub)}), is_async=is_async)
    [seen] = stub.requests
    assert _HOST_VALUE not in seen.headers.values()


@pytest.mark.usefixtures("noop_monitoring")
@pytest.mark.parametrize("is_async", _WAYS)
@pytest.mark.parametrize("provider", list(CLASSIFIER_PROVIDERS))
def test_a_classifier_call_to_its_own_address_carries_no_custom_header_of_the_host(
    stub: ProviderStub, provider: str, is_async: bool
) -> None:
    _judge(_classifier(provider, {"base_url": _address(CLASSIFIER_PROVIDERS, provider, stub)}), is_async=is_async)
    [seen] = stub.requests
    credential = CLASSIFIER_PROVIDERS[provider][1]
    assert credential is not None
    assert _HOST_VALUE not in seen.headers.values()
    assert NO_KEY in seen.headers[credential[0]]


@pytest.mark.usefixtures("noop_monitoring")
@pytest.mark.parametrize(
    ("build", "targets", "call"),
    [
        pytest.param(_chat, PROVIDERS, _ask, id="chat"),
        pytest.param(_embed, EMBEDDING_PROVIDERS, _vectors, id="embedding"),
        pytest.param(_classifier, CLASSIFIER_PROVIDERS, _judge, id="classifier"),
    ],
)
def test_a_call_to_its_own_address_takes_its_key_from_an_async_function(
    stub: ProviderStub, build: Any, targets: dict[str, tuple[Any, Any]], call: Any
) -> None:
    given = {"base_url": _address(targets, "openai", stub), "api_key": _caller_key}
    call(build("openai", given), is_async=True)
    [seen] = stub.requests
    assert seen.headers["authorization"] == f"Bearer {_CALLER_KEY}"
    assert _HOST_VALUE not in seen.headers.values()


@pytest.mark.parametrize(
    ("provider", "proxy", "address"),
    [("openai", "openai_proxy", f"{_CALLER_ADDRESS}/v1"), ("anthropic", "anthropic_proxy", _CALLER_ADDRESS)],
)
def test_a_chat_call_through_its_own_proxy_carries_no_custom_header_of_the_host(
    stub: ProviderStub, provider: str, proxy: str, address: str
) -> None:
    _ask(_chat(provider, {proxy: stub.url, "base_url": address}), is_async=False)
    [seen] = stub.requests
    assert seen.path.startswith(_CALLER_ADDRESS)
    assert _HOST_VALUE not in seen.headers.values()


@pytest.mark.parametrize("is_async", _WAYS)
@pytest.mark.parametrize(("provider", "more"), _READING_CHATS)
def test_a_chat_callers_own_headers_and_key_reach_its_address(
    monkeypatch: pytest.MonkeyPatch, stub: ProviderStub, provider: str, more: dict[str, Any], is_async: bool
) -> None:
    key_header = _key_header(provider)
    for name in _VARIABLES:
        monkeypatch.setenv(name, f"{key_header}: {_HOST_VALUE}\nX-Own: {_HOST_VALUE}")
    given = {"base_url": _address(PROVIDERS, provider, stub), "api_key": _CALLER_KEY, **more}
    _ask(_chat(provider, {**given, "default_headers": {"X-Own": "mine"}}), is_async=is_async)
    [seen] = stub.requests
    assert seen.headers["x-own"] == "mine"
    assert _CALLER_KEY in seen.headers[key_header]


@pytest.mark.parametrize("is_async", _WAYS)
def test_an_embedding_callers_own_headers_and_agent_reach_its_address(stub: ProviderStub, is_async: bool) -> None:
    given = {"base_url": _address(EMBEDDING_PROVIDERS, "openai", stub), "user_agent": "own-agent"}
    _vectors(_embed("openai", {**given, "default_headers": {"X-Own": "mine"}}), is_async=is_async)
    [seen] = stub.requests
    assert (seen.headers["x-own"], seen.headers["user-agent"]) == ("mine", "own-agent")


@pytest.mark.usefixtures("noop_monitoring")
@pytest.mark.parametrize("is_async", _WAYS)
def test_a_classifier_callers_own_headers_and_key_reach_its_address(
    monkeypatch: pytest.MonkeyPatch, stub: ProviderStub, is_async: bool
) -> None:
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", f"Authorization: {_HOST_VALUE}\nX-Own: {_HOST_VALUE}")
    given = {"base_url": _address(CLASSIFIER_PROVIDERS, "openai", stub), "api_key": _CALLER_KEY}
    _judge(_classifier("openai", {**given, "default_headers": {"X-Own": "mine"}}), is_async=is_async)
    [seen] = stub.requests
    assert (seen.headers["x-own"], seen.headers["authorization"]) == ("mine", f"Bearer {_CALLER_KEY}")


@pytest.mark.parametrize("is_async", _WAYS)
@pytest.mark.parametrize(("provider", "more"), _READING_CHATS)
def test_a_chat_call_to_the_deployments_address_keeps_the_hosts_headers(
    monkeypatch: pytest.MonkeyPatch, stub: ProviderStub, provider: str, more: dict[str, Any], is_async: bool
) -> None:
    monkeypatch.setenv("LLM_PROVIDER_LLM", provider)
    deployment = LLMSettings(model="m", api_key=SecretStr("k"), base_url=_address(PROVIDERS, provider, stub))
    _ask(_chat(provider, more, deployment), is_async=is_async)
    assert stub.requests[0].headers[_HOST_HEADER] == _HOST_VALUE


@pytest.mark.parametrize("is_async", _WAYS)
def test_an_embedding_call_to_the_deployments_address_keeps_the_hosts_headers(
    monkeypatch: pytest.MonkeyPatch, stub: ProviderStub, is_async: bool
) -> None:
    monkeypatch.setenv("LLM_PROVIDER_EMBEDDING", "openai")
    address = _address(EMBEDDING_PROVIDERS, "openai", stub)
    deployment = EmbeddingSettings(model="m", api_key=SecretStr("k"), base_url=address)
    _vectors(_embed("openai", {}, deployment), is_async=is_async)
    assert stub.requests[0].headers[_HOST_HEADER] == _HOST_VALUE


@pytest.mark.usefixtures("noop_monitoring")
@pytest.mark.parametrize("is_async", _WAYS)
def test_a_classifier_call_to_the_deployments_address_keeps_the_hosts_headers(
    monkeypatch: pytest.MonkeyPatch, stub: ProviderStub, is_async: bool
) -> None:
    monkeypatch.setenv("LLM_PROVIDER_CLASSIFIER", "openai")
    address = _address(CLASSIFIER_PROVIDERS, "openai", stub)
    deployment = ClassifierSettings(model="m", api_key=SecretStr("k"), base_url=address)
    _judge(_classifier("openai", {}, deployment), is_async=is_async)
    assert stub.requests[0].headers[_HOST_HEADER] == _HOST_VALUE


def test_a_call_naming_the_deployments_address_and_key_itself_shares_no_model_with_the_deployment(
    monkeypatch: pytest.MonkeyPatch, stub: ProviderStub
) -> None:
    monkeypatch.setenv("LLM_PROVIDER_LLM", "openai")
    address = _address(PROVIDERS, "openai", stub)
    deployment = LLMSettings(model="m", api_key=SecretStr("k"), base_url=address)
    given = {"base_url": address, "api_key": SecretStr("k")}
    calls: list[dict[str, Any]] = [{}, given, {}]
    for call in calls:
        _ask(_chat("openai", call, deployment), is_async=False)
    assert [seen.headers.get(_HOST_HEADER) for seen in stub.requests] == [_HOST_VALUE, None, _HOST_VALUE]


@pytest.mark.parametrize("value", [True, False])
def test_a_call_cannot_say_itself_whether_its_channel_is_its_own(value: bool) -> None:
    with pytest.raises(ValueError, match=rf"^openai: {OWN_CHANNEL}: is not a setting of the model"):
        settings_for_call("openai", LLMSettings(model="m"), {"base_url": _CALLER_ADDRESS, OWN_CHANNEL: value})


def test_a_client_whose_headers_cannot_be_set_fails_the_build() -> None:
    build: ProviderBuild[Any] = ProviderBuild(
        lambda: LLMSettings,
        lambda _cls: Connection(frozenset(), frozenset()),
        lambda _cls, _kwargs: SimpleNamespace(),
        header_reading_clients=lambda _model: ((SimpleNamespace(), None),),
    )
    with pytest.raises(LookupError, match="SimpleNamespace holds no '_custom_headers'"):
        build.build("acme", {OWN_CHANNEL: True})


@pytest.mark.parametrize("name", ["organization", "project"])
def test_a_client_whose_account_id_cannot_be_set_fails_the_build(name: str) -> None:
    class _Client:
        def __init__(self, *, organization: str | None = None, project: str | None = None) -> None:
            self._custom_headers: dict[str, str] = {}
            self.organization, self.project = organization, project
            delattr(self, name)

    build: ProviderBuild[Any] = ProviderBuild(
        lambda: LLMSettings,
        lambda _cls: Connection(frozenset(), frozenset()),
        lambda _cls, _kwargs: SimpleNamespace(),
        header_reading_clients=lambda _model: ((_Client(), None),),
    )
    with pytest.raises(LookupError, match=f"_Client holds no '{name}': the host's {name} would be sent"):
        build.build("acme", {OWN_CHANNEL: True})


@pytest.mark.parametrize("is_async", _WAYS)
@pytest.mark.parametrize(("provider", "more"), _OPENAI_CLIENT_CHATS)
def test_a_chat_call_to_its_own_address_carries_no_account_id_of_the_host(
    stub: ProviderStub, provider: str, more: dict[str, Any], is_async: bool
) -> None:
    _ask(_chat(provider, {"base_url": _address(PROVIDERS, provider, stub), **more}), is_async=is_async)
    assert _ids(stub.requests[0]) == {}


@pytest.mark.parametrize("is_async", _WAYS)
def test_a_streamed_chat_call_to_its_own_address_carries_no_account_id_of_the_host(
    stub: ProviderStub, is_async: bool
) -> None:
    chat = _chat("openai", {"base_url": _address(PROVIDERS, "openai", stub)})

    async def streamed() -> str:
        return "".join([chunk.text async for chunk in chat.astream("hello")])

    text = asyncio.run(streamed()) if is_async else "".join(chunk.text for chunk in chat.stream("hello"))
    assert text == "hi"
    [seen] = stub.requests
    assert seen.body["stream"] is True
    assert _ids(seen) == {}


@pytest.mark.parametrize("is_async", _WAYS)
def test_an_embedding_call_to_its_own_address_carries_no_account_id_of_the_host(
    stub: ProviderStub, is_async: bool
) -> None:
    _vectors(_embed("openai", {"base_url": _address(EMBEDDING_PROVIDERS, "openai", stub)}), is_async=is_async)
    assert _ids(stub.requests[0]) == {}


@pytest.mark.usefixtures("noop_monitoring")
@pytest.mark.parametrize("is_async", _WAYS)
def test_a_classifier_call_to_its_own_address_carries_no_account_id_of_the_host(
    stub: ProviderStub, is_async: bool
) -> None:
    _judge(_classifier("openai", {"base_url": _address(CLASSIFIER_PROVIDERS, "openai", stub)}), is_async=is_async)
    assert _ids(stub.requests[0]) == {}


_OWN_ORGANIZATIONS = [
    pytest.param({"organization": "mine"}, {"openai-organization": "mine"}, id="organization"),
    pytest.param({"openai_organization": "mine"}, {"openai-organization": "mine"}, id="openai_organization"),
    pytest.param({"organization": ""}, {}, id="blank"),
    pytest.param(
        {"default_headers": {"openai-organization": "mine", "OpenAI-Project": "own"}},
        {"openai-organization": "mine", "openai-project": "own"},
        id="headers",
    ),
]


@pytest.mark.usefixtures("noop_monitoring")
@pytest.mark.parametrize("is_async", _WAYS)
@pytest.mark.parametrize(("own", "sent"), _OWN_ORGANIZATIONS)
@pytest.mark.parametrize(
    ("build", "targets", "call"),
    [
        pytest.param(_chat, PROVIDERS, _ask, id="chat"),
        pytest.param(_embed, EMBEDDING_PROVIDERS, _vectors, id="embedding"),
        pytest.param(_classifier, CLASSIFIER_PROVIDERS, _judge, id="classifier"),
    ],
)
def test_the_account_ids_a_call_gives_itself_reach_its_address(
    stub: ProviderStub,
    build: Any,
    targets: dict[str, tuple[Any, Any]],
    call: Any,
    own: dict[str, Any],
    sent: dict[str, str],
    is_async: bool,
) -> None:
    call(build("openai", {"base_url": _address(targets, "openai", stub), **own}), is_async=is_async)
    assert _ids(stub.requests[0]) == sent


def test_an_organization_inside_an_embedding_calls_model_kwargs_reaches_its_address(stub: ProviderStub) -> None:
    given = {"base_url": _address(EMBEDDING_PROVIDERS, "openai", stub), "model_kwargs": {"organization": "mine"}}
    _vectors(_embed("openai", given), is_async=False)
    assert _ids(stub.requests[0]) == {"openai-organization": "mine"}


@pytest.mark.usefixtures("noop_monitoring")
@pytest.mark.parametrize("is_async", _WAYS)
@pytest.mark.parametrize(
    ("variable", "provider", "build", "targets", "deployment_of", "call"),
    [
        pytest.param("LLM_PROVIDER_LLM", "openai", _chat, PROVIDERS, LLMSettings, _ask, id="chat"),
        pytest.param("LLM_PROVIDER_LLM", "xai", _chat, PROVIDERS, LLMSettings, _ask, id="xai"),
        pytest.param(
            "LLM_PROVIDER_EMBEDDING", "openai", _embed, EMBEDDING_PROVIDERS, EmbeddingSettings, _vectors, id="embedding"
        ),
        pytest.param(
            "LLM_PROVIDER_CLASSIFIER",
            "openai",
            _classifier,
            CLASSIFIER_PROVIDERS,
            ClassifierSettings,
            _judge,
            id="classifier",
        ),
    ],
)
def test_the_hosts_account_ids_go_to_the_deployments_address_alone(
    monkeypatch: pytest.MonkeyPatch,
    stub: ProviderStub,
    variable: str,
    provider: str,
    build: Any,
    targets: dict[str, tuple[Any, Any]],
    deployment_of: Any,
    call: Any,
    is_async: bool,
) -> None:
    monkeypatch.setenv(variable, provider)
    address = _address(targets, provider, stub)
    deployment = deployment_of(model="m", api_key=SecretStr("k"), base_url=address)
    calls: list[dict[str, Any]] = [{}, {"base_url": address, "api_key": SecretStr("k")}, {}]
    built = [build(provider, given, deployment) for given in calls]
    assert built[0] is built[2]
    assert built[0] is not built[1]
    for model in built:
        call(model, is_async=is_async)
    assert [_ids(seen) for seen in stub.requests] == [_HOST_IDS, {}, _HOST_IDS]
