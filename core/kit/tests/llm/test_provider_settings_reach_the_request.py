"""Every setting handed to a provider build reaches that provider, or the build refuses it naming it.

Each provider's chat model and embedding model is built through the kit against a local stub of its
HTTP API, invoked once, and the request the stub received is read: a setting the provider sends shows in the request
body, a connection setting shows on the request (the credential header) or on the client, and a
setting the provider can carry neither way is refused at build.
"""

import time
from collections.abc import Callable, Mapping
from types import ModuleType
from typing import Any, ClassVar

import pytest

from tai42_kit.llm import classifier, embedding, models

from ._provider_stub import (
    CLASSIFIER_PROVIDERS,
    EMBEDDING_PROVIDERS,
    PROVIDERS,
    VENDOR_IMPORT_WARNINGS,
    ProviderStub,
    build_against,
)

pytestmark = [*VENDOR_IMPORT_WARNINGS, pytest.mark.usefixtures("mistral_token_count_by_length")]

_REFUSED = object()
# The setting selects the request's URL path (the API version segment).
_IN_PATH = object()

# (provider, setting, value) -> where the value shows in the request body, or _REFUSED.
_EXPECTED: dict[str, dict[str, Any]] = {
    "openai": {
        "temperature": ("temperature",),
        "max_tokens": ("max_completion_tokens",),
        "top_p": ("top_p",),
        "top_k": _REFUSED,
        "n": ("n",),
        "api_version": _REFUSED,
        "reasoning_effort": ("reasoning_effort",),
        "seed": ("seed",),
        "frobnicate": _REFUSED,
        "max_output_tokens": _REFUSED,
        "instructions": _REFUSED,
    },
    "xai": {
        "temperature": ("temperature",),
        "max_tokens": ("max_tokens",),
        "top_p": ("top_p",),
        "top_k": _REFUSED,
        "n": ("n",),
        "api_version": _REFUSED,
        "reasoning_effort": ("reasoning_effort",),
        "seed": ("seed",),
        "frobnicate": _REFUSED,
        "max_output_tokens": _REFUSED,
        "instructions": _REFUSED,
        "openai_proxy": _REFUSED,
        "openai_api_base": _REFUSED,
        "openai_api_key": _REFUSED,
        "openai_organization": _REFUSED,
        "organization": _REFUSED,
        "http_socket_options": _REFUSED,
    },
    "mistral": {
        "temperature": ("temperature",),
        "max_tokens": ("max_tokens",),
        "top_p": ("top_p",),
        "top_k": ("top_k",),
        "n": ("n",),
        "api_version": _REFUSED,
        "reasoning_effort": ("reasoning_effort",),
        "seed": ("seed",),
        "frobnicate": ("frobnicate",),
        "max_concurrent_requests": _REFUSED,
    },
    "anthropic": {
        "temperature": ("temperature",),
        "max_tokens": ("max_tokens",),
        "top_p": ("top_p",),
        "top_k": ("top_k",),
        "n": _REFUSED,
        "api_version": _REFUSED,
        "reasoning_effort": ("output_config", "effort"),
        "seed": _REFUSED,
        "frobnicate": _REFUSED,
        "speed": _REFUSED,
    },
    "google": {
        "temperature": ("generationConfig", "temperature"),
        "max_tokens": ("generationConfig", "maxOutputTokens"),
        "top_p": ("generationConfig", "topP"),
        "top_k": ("generationConfig", "topK"),
        "n": ("generationConfig", "candidateCount"),
        "api_version": _IN_PATH,
        "reasoning_effort": ("generationConfig", "thinkingConfig", "thinking_level"),
        "seed": ("generationConfig", "seed"),
        "frobnicate": _REFUSED,
    },
    "ollama": {
        "temperature": ("options", "temperature"),
        "max_tokens": ("options", "num_predict"),
        "top_p": ("options", "top_p"),
        "top_k": ("options", "top_k"),
        "n": _REFUSED,
        "api_version": _REFUSED,
        "reasoning_effort": ("think",),
        "seed": ("options", "seed"),
        "frobnicate": _REFUSED,
    },
    "huggingface": {
        "temperature": ("temperature",),
        "max_tokens": ("max_tokens",),
        "top_p": ("top_p",),
        "top_k": _REFUSED,
        "n": ("n",),
        "api_version": _REFUSED,
        "reasoning_effort": _REFUSED,
        "seed": ("seed",),
        "frobnicate": _REFUSED,
    },
}

_VALUES: dict[str, Any] = {
    "temperature": 0.25,
    "max_tokens": 7,
    "top_p": 0.5,
    "top_k": 3,
    "n": 2,
    "api_version": "v9",
    "api_key": "k",
    "reasoning_effort": "low",
    "seed": 42,
    "frobnicate": 3,
    "max_output_tokens": 7,
    "max_concurrent_requests": 1,
    "instructions": "be brief",
    "speed": "fast",
    "openai_proxy": "http://127.0.0.1:1",
    "openai_api_base": "http://127.0.0.1:1",
    "openai_api_key": "k",
    "openai_organization": "o",
    "organization": "o",
    "http_socket_options": [],
}

# What a sent value looks like where the provider encodes it differently.
_SENT_AS: dict[tuple[str, str], Any] = {
    ("anthropic", "reasoning_effort"): "low",
    ("google", "reasoning_effort"): "LOW",
    ("google", "top_k"): 3.0,
}


def _cases() -> list[Any]:
    return [
        pytest.param(provider, setting, id=f"{provider}-{setting}")
        for provider, table in _EXPECTED.items()
        for setting in table
    ]


@pytest.mark.parametrize(("provider", "setting"), _cases())
def test_a_setting_reaches_the_request_or_is_refused_at_build(stub: ProviderStub, provider: str, setting: str) -> None:
    expected = _EXPECTED[provider][setting]
    value = _VALUES[setting]
    if expected is _REFUSED:
        with pytest.raises(ValueError, match=rf"{provider}: .*'{setting}'"):
            build_against(provider, stub, **{setting: value})
        assert stub.requests == []
        return
    build_against(provider, stub, **{setting: value}).invoke("hello")
    assert len(stub.requests) == 1
    if expected is _IN_PATH:
        assert f"/{value}/" in stub.requests[0].path
        return
    sent: Any = stub.requests[0].body
    for key in expected:
        sent = sent[key]
    assert sent == _SENT_AS.get((provider, setting), value)


@pytest.mark.parametrize("provider", list(PROVIDERS))
def test_the_connection_settings_reach_the_request(stub: ProviderStub, provider: str) -> None:
    build_against(provider, stub).invoke("hello")
    assert len(stub.requests) == 1
    header = PROVIDERS[provider][1]
    if header is not None:
        assert stub.requests[0].headers[header[0]] == header[1]


def test_huggingface_sends_its_model_to_a_server_at_an_address(stub: ProviderStub) -> None:
    build_against("huggingface", stub).invoke("hello")
    assert stub.requests[0].body["model"] == "m"


def test_a_model_named_in_huggingfaces_extra_body_goes_out_as_written(stub: ProviderStub) -> None:
    build_against("huggingface", stub, extra_body={"model": "b"}).invoke("hello")
    assert stub.requests[0].body["model"] == "b"


def test_huggingface_sends_no_generation_setting_nobody_configured(stub: ProviderStub) -> None:
    build_against("huggingface", stub).invoke("hello")
    body = stub.requests[0].body
    assert {"max_tokens", "temperature", "top_p", "seed", "n"}.isdisjoint(body), body


@pytest.mark.parametrize("provider", list(PROVIDERS))
def test_no_temperature_is_sent_when_none_is_given(stub: ProviderStub, provider: str) -> None:
    build_against(provider, stub).invoke("hello")
    body = stub.requests[0].body
    assert "temperature" not in {**body, **body.get("generationConfig", {}), **body.get("options", {})}


@pytest.mark.parametrize("provider", ["openai", "xai"])
def test_a_model_kwargs_entry_the_sdk_call_does_not_take_is_refused_at_build(stub: ProviderStub, provider: str) -> None:
    with pytest.raises(ValueError, match=rf"{provider}: 'frobnicate' cannot reach the provider"):
        build_against(provider, stub, model_kwargs={"frobnicate": 1})
    assert stub.requests == []


def test_a_model_kwargs_entry_the_sdk_call_takes_is_sent(stub: ProviderStub) -> None:
    build_against("openai", stub, model_kwargs={"user": "u-1"}).invoke("hello")
    assert stub.requests[0].body["user"] == "u-1"


# The chat model moves a declared field given inside ``model_kwargs`` into that field and warns.
@pytest.mark.filterwarnings("ignore:Parameters {'temperature'} should be specified explicitly:UserWarning")
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_a_declared_setting_given_in_model_kwargs_is_sent(stub: ProviderStub, provider: str) -> None:
    build_against(provider, stub, model_kwargs={"temperature": 0.3}).invoke("hello")
    assert stub.requests[0].body["temperature"] == 0.3


# kind -> (its build table, its build, the kwargs that point a provider's model of that kind at the stub)
_BUILDS: dict[str, tuple[Mapping[str, Any], Callable[..., Any], Callable[[str, ProviderStub], dict[str, Any]]]] = {
    "chat": (models._CHAT_BUILDS, models._build_llm, lambda provider, stub: PROVIDERS[provider][0](stub.url)),
    "embedding": (
        embedding._EMBEDDING_BUILDS,
        embedding._build_embedding,
        lambda provider, stub: EMBEDDING_PROVIDERS[provider][0](stub.url),
    ),
    "classifier": (
        classifier._CLASSIFIER_BUILDS,
        classifier._build_classifier,
        lambda provider, stub: CLASSIFIER_PROVIDERS[provider][0](stub.url),
    ),
}


def _connection_cases() -> list[Any]:
    return [
        pytest.param(kind, provider, id=f"{kind}-{provider}")
        for kind, (table, _, _) in _BUILDS.items()
        for provider in table
    ]


@pytest.mark.parametrize(("kind", "provider"), _connection_cases())
def test_a_connection_setting_given_in_model_kwargs_is_refused_naming_it(
    stub: ProviderStub, kind: str, provider: str
) -> None:
    table, build, target = _BUILDS[kind]
    connection = table[provider].connection()

    def outcome(name: str) -> str:
        try:
            build(provider, model="m", **target(provider, stub), model_kwargs={name: stub.url})
        except ValueError as refused:
            return str(refused)
        return "built"

    names = sorted(connection.channel | connection.key)
    assert names
    assert {name: outcome(name) for name in names} == {
        name: (
            f"{provider}: model_kwargs[{name!r}] cannot be given inside model_kwargs: "
            "a connection setting is given under its own name"
        )
        for name in names
    }
    assert stub.requests == []


# provider -> how the built model exposes the request timeout its client applies.
_TIMEOUT_OF: dict[str, Any] = {
    "openai": lambda llm: llm.request_timeout.read,
    "xai": lambda llm: llm.request_timeout,
    "mistral": lambda llm: llm.timeout,
    "anthropic": lambda llm: llm.default_request_timeout,
    "google": lambda llm: llm.timeout,
    "ollama": lambda llm: llm.client_kwargs["timeout"],
    "huggingface": lambda llm: llm.llm.timeout,
}


@pytest.mark.parametrize("provider", list(PROVIDERS))
def test_the_timeout_is_applied_by_the_client(stub: ProviderStub, provider: str) -> None:
    llm = build_against(provider, stub, timeout=9)
    assert _TIMEOUT_OF[provider](llm) == 9


@pytest.fixture
def _no_wait_between_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)


# (what is given, the requests a call that always fails then makes)
_TRIES = [({"max_retries": 0}, 1), ({"max_retries": 1}, 2), ({"max_retries": 2}, 3), ({"max_retries": "2"}, 3)]


# How a request fails that each provider's client sends again.
_FAILURE_SENT_AGAIN: dict[str, Any] = {"openai": 503, "xai": 503, "mistral": "drop", "anthropic": 503, "google": 503}


def _requests_of_a_failed_call(stub: ProviderStub, failure: Any, call: Callable[[], object]) -> int:
    stub.failure = failure
    with pytest.raises(Exception):  # noqa: B017, PT011 - each provider's client gives up with its own error; the requests are what is counted
        call()
    return len(stub.requests)


@pytest.mark.usefixtures("_no_wait_between_tries")
@pytest.mark.parametrize(("given", "requests"), _TRIES)
@pytest.mark.parametrize("provider", list(_FAILURE_SENT_AGAIN))
def test_max_retries_counts_the_tries_after_the_first(
    stub: ProviderStub, provider: str, given: dict[str, Any], requests: int
) -> None:
    llm = build_against(provider, stub, **given)
    assert _requests_of_a_failed_call(stub, _FAILURE_SENT_AGAIN[provider], lambda: llm.invoke("hello")) == requests


# The chat model moves a declared field given inside ``model_kwargs`` into that field and warns.
@pytest.mark.filterwarnings("ignore:Parameters {'max_retries'} should be specified explicitly:UserWarning")
@pytest.mark.usefixtures("_no_wait_between_tries")
@pytest.mark.parametrize(
    ("provider", "given"), [("google", {"retries": 1}), ("mistral", {"model_kwargs": {"max_retries": 1}})]
)
def test_max_retries_counts_the_same_under_each_name_it_is_given(
    stub: ProviderStub, provider: str, given: dict[str, Any]
) -> None:
    llm = build_against(provider, stub, **given)
    assert _requests_of_a_failed_call(stub, _FAILURE_SENT_AGAIN[provider], lambda: llm.invoke("hello")) == 2


@pytest.mark.parametrize("provider", ["mistral", "google"])
def test_a_max_retries_that_is_no_number_is_refused_by_name(stub: ProviderStub, provider: str) -> None:
    with pytest.raises(ValueError, match=f"{provider}: max_retries: "):
        build_against(provider, stub, max_retries="many")


@pytest.mark.parametrize("provider", ["mistral", "google"])
def test_the_librarys_own_count_stands_when_no_max_retries_is_given(stub: ProviderStub, provider: str) -> None:
    llm = build_against(provider, stub)
    assert llm.max_retries == type(llm).model_fields["max_retries"].default


# -- embedding builders ------------------------------------------------------------------------------

# The request header a setting shows as.
_HEADER = object()

# (provider, setting) -> where the value shows in the request body, _HEADER, _IN_PATH, or _REFUSED.
_EMBEDDING_EXPECTED: dict[str, dict[str, Any]] = {
    "openai": {
        "user_agent": _HEADER,
        "api_version": _REFUSED,
        "task": _REFUSED,
        "dimensions": ("dimensions",),
        "model_kwargs": ("user",),
        "frobnicate": _REFUSED,
        "headers": _REFUSED,
        "retry_min_seconds": _REFUSED,
        "retry_max_seconds": _REFUSED,
    },
    "mistral": {
        "user_agent": _REFUSED,
        "api_version": _REFUSED,
        "task": _REFUSED,
        "dimensions": _REFUSED,
        "model_kwargs": _REFUSED,
        "frobnicate": _REFUSED,
        "max_concurrent_requests": _REFUSED,
    },
    "google": {
        "user_agent": _HEADER,
        "api_version": _IN_PATH,
        "timeout": _REFUSED,
        "task": _REFUSED,
        "dimensions": _REFUSED,
        "model_kwargs": _REFUSED,
        "request_options": _REFUSED,
        "frobnicate": _REFUSED,
    },
    "ollama": {
        "user_agent": _REFUSED,
        "api_version": _REFUSED,
        "task": _REFUSED,
        "dimensions": ("dimensions",),
        "model_kwargs": _REFUSED,
        "frobnicate": _REFUSED,
    },
    "huggingface": {
        "base_url": _REFUSED,
        "timeout": _REFUSED,
        "user_agent": _REFUSED,
        "api_version": _REFUSED,
        "task": _REFUSED,
        "frobnicate": _REFUSED,
    },
}

_EMBEDDING_VALUES: dict[str, Any] = {
    "base_url": "http://127.0.0.1:1",
    "api_key": "k",
    "timeout": 9,
    "user_agent": "ua-x",
    "api_version": "v9",
    "task": "feature-extraction",
    "dimensions": 4,
    "model_kwargs": {"user": "u-1"},
    "request_options": {"timeout": 9},
    "frobnicate": 3,
    "headers": {"x-tenant": "a"},
    "retry_min_seconds": 1,
    "retry_max_seconds": 2,
    "max_concurrent_requests": 1,
}
_EMBEDDING_SENT_AS: dict[tuple[str, str], Any] = {("openai", "model_kwargs"): "u-1"}


def _build_embedding(provider: str, stub: ProviderStub, **settings: Any) -> Any:
    target, _ = EMBEDDING_PROVIDERS[provider]
    return embedding._build_embedding(provider, model="m", **{**target(stub.url), **settings})


def _embedding_cases() -> list[Any]:
    return [
        pytest.param(provider, setting, id=f"{provider}-{setting}")
        for provider, table in _EMBEDDING_EXPECTED.items()
        for setting in table
    ]


@pytest.mark.parametrize(("provider", "setting"), _embedding_cases())
def test_an_embedding_setting_reaches_the_request_or_is_refused_at_build(
    stub: ProviderStub, provider: str, setting: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if provider == "huggingface":
        # The local model's loader decides what the class carries; a recording stand-in for it.
        _install_sentence_transformers(monkeypatch)
    expected = _EMBEDDING_EXPECTED[provider][setting]
    value = _EMBEDDING_VALUES[setting]
    if expected is _REFUSED:
        with pytest.raises(ValueError, match=rf"{provider}: .*'{setting}'"):
            _build_embedding(provider, stub, **{setting: value})
        assert stub.requests == []
        return
    _build_embedding(provider, stub, **{setting: value}).embed_query("hello")
    assert len(stub.requests) == 1
    seen = stub.requests[0]
    if expected is _IN_PATH:
        assert f"/{value}/" in seen.path
        return
    if expected is _HEADER:
        # The SDK may lead with its own product token; the configured agent is sent after it.
        assert seen.headers["user-agent"].endswith(value)
        return
    sent: Any = seen.body
    for key in expected:
        sent = sent[key]
    assert sent == _EMBEDDING_SENT_AS.get((provider, setting), value)


@pytest.mark.parametrize("provider", [name for name, spec in EMBEDDING_PROVIDERS.items() if spec[1] is not None])
def test_the_embedding_connection_settings_reach_the_request(stub: ProviderStub, provider: str) -> None:
    _build_embedding(provider, stub).embed_query("hello")
    assert len(stub.requests) == 1
    header = EMBEDDING_PROVIDERS[provider][1]
    assert header is not None
    assert stub.requests[0].headers[header[0]] == header[1]


def test_an_openai_embedding_address_of_its_own_is_sent_the_text(stub: ProviderStub) -> None:
    _build_embedding("openai", stub).embed_query("hello")
    assert stub.requests[0].body["input"] == ["hello"]


@pytest.mark.parametrize(
    "chosen",
    [{"check_embedding_ctx_length": True}, {"embedding_ctx_length": 100}, {"tiktoken_model_name": "gpt-4o"}],
    ids=lambda chosen: next(iter(chosen)),
)
def test_an_openai_embedding_callers_token_choice_stands_at_its_own_address(
    stub: ProviderStub, chosen: dict[str, Any]
) -> None:
    assert _build_embedding("openai", stub, **chosen).check_embedding_ctx_length is True


def test_an_openai_embedding_without_an_address_of_its_own_keeps_the_librarys_token_check() -> None:
    built: Any = embedding._build_embedding("openai", model="m", api_key="k")

    assert built.check_embedding_ctx_length is True


def test_an_openai_embedding_field_given_in_model_kwargs_is_set(stub: ProviderStub) -> None:
    _build_embedding("openai", stub, model_kwargs={"dimensions": 512, "user": "u-1"}).embed_query("hello")
    body = stub.requests[0].body
    assert (body["dimensions"], body["user"]) == (512, "u-1")


def test_an_openai_embedding_field_given_flat_and_in_model_kwargs_is_refused(stub: ProviderStub) -> None:
    with pytest.raises(
        ValueError, match=r"openai: 'dimensions' and \"model_kwargs\['dimensions'\]\" are the same setting given twice"
    ):
        _build_embedding("openai", stub, dimensions=4, model_kwargs={"dimensions": 512})


# provider -> how the built embedding model exposes the request timeout its client applies.
_EMBEDDING_TIMEOUT_OF: dict[str, Any] = {
    "openai": lambda emb: emb.request_timeout,
    "mistral": lambda emb: emb.timeout,
    "ollama": lambda emb: emb.client_kwargs["timeout"],
}


@pytest.mark.parametrize("provider", list(_EMBEDDING_TIMEOUT_OF))
def test_the_embedding_timeout_is_applied_by_the_client(stub: ProviderStub, provider: str) -> None:
    emb = _build_embedding(provider, stub, timeout=9)
    assert _EMBEDDING_TIMEOUT_OF[provider](emb) == 9


@pytest.mark.usefixtures("_no_wait_between_tries")
@pytest.mark.parametrize(("given", "requests"), [*_TRIES, ({"max_retries": None}, 1)])
def test_a_mistral_embeddings_max_retries_counts_the_tries_after_the_first(
    stub: ProviderStub, given: dict[str, Any], requests: int
) -> None:
    emb = _build_embedding("mistral", stub, **given)
    assert _requests_of_a_failed_call(stub, 503, lambda: emb.embed_query("hello")) == requests


@pytest.mark.usefixtures("_no_wait_between_tries")
@pytest.mark.parametrize(("given", "requests"), _TRIES)
def test_an_openai_embeddings_max_retries_counts_the_tries_after_the_first(
    stub: ProviderStub, given: dict[str, Any], requests: int
) -> None:
    emb = _build_embedding("openai", stub, **given)
    assert _requests_of_a_failed_call(stub, 503, lambda: emb.embed_query("hello")) == requests


class _RecordingSentenceTransformer:
    """Stands in for ``sentence_transformers.SentenceTransformer``: records how the model is loaded."""

    loads: ClassVar[list[dict[str, Any]]] = []

    def __init__(
        self,
        model_name_or_path: str | None = None,
        *,
        device: str | None = None,
        cache_folder: str | None = None,
        revision: str | None = None,
        token: bool | str | None = None,
        model_kwargs: dict[str, Any] | None = None,
        backend: str = "torch",
    ) -> None:
        loaded = {"device": device, "revision": revision, "token": token, "model_kwargs": model_kwargs}
        load = {"name": model_name_or_path, "cache_folder": cache_folder}
        type(self).loads.append(load | {key: value for key, value in loaded.items() if value is not None})


class _SentenceTransformersModule(ModuleType):
    SentenceTransformer = _RecordingSentenceTransformer


def _install_sentence_transformers(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    import sys

    module = _SentenceTransformersModule("sentence_transformers")
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    monkeypatch.setattr(_RecordingSentenceTransformer, "loads", [])
    return _RecordingSentenceTransformer.loads


def test_the_huggingface_embedding_key_loads_the_model_as_the_hub_token(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import SecretStr

    from tai42_kit.llm.settings import EmbeddingSettings

    loads = _install_sentence_transformers(monkeypatch)
    monkeypatch.setenv("USE_HUB_KERNELS", "NO")
    embedding._cached_embedding.cache_clear()
    # The harness's real embedding leg: ``EMBEDDING_API_KEY`` carries the hub token.
    settings = EmbeddingSettings(model="org/private-model", api_key=SecretStr("hf-k"))
    embedding.get_embedding("huggingface", **settings.model_dump(exclude_none=True))
    embedding._cached_embedding.cache_clear()
    assert loads == [{"name": "org/private-model", "cache_folder": None, "token": "hf-k"}]


def test_the_huggingface_embedding_key_given_twice_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    loads = _install_sentence_transformers(monkeypatch)
    with pytest.raises(
        ValueError, match=r"huggingface: 'api_key' and \"model_kwargs\['token'\]\" are the same setting given twice"
    ):
        embedding._build_embedding("huggingface", model="m", api_key="k", model_kwargs={"token": "other"})
    assert loads == []


@pytest.mark.parametrize(
    ("host", "given", "loaded"),
    [
        (None, {}, {"use_kernels": False}),
        (None, {"model_kwargs": {"model_kwargs": {"dtype": "auto"}}}, {"dtype": "auto", "use_kernels": False}),
        (None, {"model_kwargs": {"model_kwargs": {"use_kernels": True}}}, {"use_kernels": True}),
        (None, {"backend": "onnx"}, None),
        ("YES", {}, None),
        ("NO", {}, None),
    ],
)
def test_a_local_embedding_model_takes_no_hub_kernel_unless_the_host_or_the_settings_say(
    monkeypatch: pytest.MonkeyPatch, host: str | None, given: dict[str, Any], loaded: dict[str, Any] | None
) -> None:
    loads = _install_sentence_transformers(monkeypatch)
    monkeypatch.delenv("USE_HUB_KERNELS", raising=False)
    if host is not None:
        monkeypatch.setenv("USE_HUB_KERNELS", host)
    embedding._build_embedding("huggingface", model="m", **given)
    assert [load.get("model_kwargs") for load in loads] == [loaded]


# -- a setting given twice ----------------------------------------------------------------------------

# (settings, the two names the refusal gives) for an Ollama credential or client option set two ways.
_OLLAMA_TWICE: list[Any] = [
    pytest.param({"base_url_user": True, "api_key": "k"}, "'api_key' and 'base_url'", id="key-in-url-and-api_key"),
    pytest.param(
        {"base_url_user": "schemeless", "api_key": "k"}, "'api_key' and 'base_url'", id="key-in-schemeless-url"
    ),
    pytest.param(
        {"api_key": "k", "client_kwargs": {"headers": {"Authorization": "Bearer other"}}},
        "'api_key' and \"client_kwargs\\['headers'\\]\\['Authorization'\\]\"",
        id="header-any-letter-case",
    ),
    pytest.param(
        {"api_key": "k", "sync_client_kwargs": {"headers": {"Authorization": "Bearer other"}}},
        "'api_key' and \"sync_client_kwargs\\['headers'\\]\\['Authorization'\\]\"",
        id="per-client-header",
    ),
    pytest.param(
        {"timeout": 9, "async_client_kwargs": {"timeout": 3}},
        "'timeout' and \"async_client_kwargs\\['timeout'\\]\"",
        id="per-client-timeout",
    ),
]


def _ollama_settings(stub: ProviderStub, settings: dict[str, Any]) -> dict[str, Any]:
    settings = dict(settings)
    user = settings.pop("base_url_user", False)
    if user == "schemeless":
        base = stub.url.replace("http://", "user:pass@")
    elif user:
        base = stub.url.replace("http://", "http://user:pass@")
    else:
        base = stub.url
    return {"base_url": base, **settings}


@pytest.mark.parametrize(("settings", "names"), _OLLAMA_TWICE)
def test_an_ollama_chat_option_set_twice_is_refused_naming_both(
    stub: ProviderStub, settings: dict[str, Any], names: str
) -> None:
    with pytest.raises(ValueError, match=rf"ollama: {names} are the same setting given twice"):
        models._build_llm("ollama", model="m", **_ollama_settings(stub, settings))
    assert stub.requests == []


@pytest.mark.parametrize(("settings", "names"), _OLLAMA_TWICE)
def test_an_ollama_embedding_option_set_twice_is_refused_naming_both(
    stub: ProviderStub, settings: dict[str, Any], names: str
) -> None:
    with pytest.raises(ValueError, match=rf"ollama: {names} are the same setting given twice"):
        embedding._build_embedding("ollama", model="m", **_ollama_settings(stub, settings))
    assert stub.requests == []


def test_a_mistral_embedding_base_url_given_twice_is_refused_naming_both(stub: ProviderStub) -> None:
    with pytest.raises(ValueError, match=r"mistral: 'base_url' and 'endpoint' are the same setting given twice"):
        embedding._build_embedding("mistral", model="m", api_key="k", base_url=stub.url, endpoint=stub.url)
    assert stub.requests == []


# -- a header given twice in another letter case --------------------------------------------------------

_HEADER_TWICE: list[Any] = [
    pytest.param("openai", "default_headers", id="openai-default_headers"),
    pytest.param("google", "additional_headers", id="google-additional_headers"),
]


@pytest.mark.parametrize(("provider", "container"), _HEADER_TWICE)
def test_an_embedding_user_agent_given_twice_in_any_letter_case_is_refused(
    stub: ProviderStub, provider: str, container: str
) -> None:
    with pytest.raises(
        ValueError,
        match=rf"{provider}: 'user_agent' and \"{container}\['User-Agent'\]\" are the same setting given twice",
    ):
        _build_embedding(provider, stub, user_agent="ua-flat", **{container: {"User-Agent": "ua-other"}})
    assert stub.requests == []


def test_the_huggingface_embedding_key_and_a_flat_token_are_refused_naming_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loads = _install_sentence_transformers(monkeypatch)
    with pytest.raises(ValueError, match=r"huggingface: 'api_key' and 'token' are the same setting given twice"):
        embedding._build_embedding("huggingface", model="m", api_key="k", token="other")
    assert loads == []


@pytest.mark.parametrize(
    ("settings", "place"),
    [
        pytest.param({"extra_headers": {"User-Agent": "ua-xh"}}, "extra_headers\\['User-Agent'\\]", id="flat"),
        pytest.param({"extra_headers": {"user-agent": "ua-xh"}}, "extra_headers\\['user-agent'\\]", id="lower"),
        pytest.param(
            {"model_kwargs": {"extra_headers": {"USER-AGENT": "ua-xh"}}},
            "model_kwargs\\['extra_headers'\\]\\['USER-AGENT'\\]",
            id="in-model_kwargs",
        ),
    ],
)
def test_an_openai_embedding_user_agent_also_in_extra_headers_is_refused(
    stub: ProviderStub, settings: dict[str, Any], place: str
) -> None:
    with pytest.raises(ValueError, match=rf"openai: 'user_agent' and \"{place}\" are the same setting given twice"):
        _build_embedding("openai", stub, user_agent="ua-flat", **settings)
    assert stub.requests == []


def test_an_unread_field_inside_model_kwargs_is_refused(stub: ProviderStub) -> None:
    with pytest.raises(ValueError, match=r"mistral: 'max_concurrent_requests' cannot reach the provider"):
        build_against("mistral", stub, model_kwargs={"max_concurrent_requests": 2})
    assert stub.requests == []
