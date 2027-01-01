"""Provider-selection + factory logic for _build_llm / _build_embedding.

Each non-openai provider's backend is a heavy optional extra, so the per-provider
match branch is exercised by injecting a fake backend module into sys.modules —
this proves the selection wiring (right class, kwargs forwarded) without the real
package or any API key. The openai branch (core dep) is built for real.
"""

import asyncio
import hashlib
import importlib
import sys
import types
import warnings
from typing import Any, ClassVar, override

import pytest
from langchain_core import decisions
from langchain_core.runnables import Runnable
from pydantic import BaseModel, ConfigDict, SecretStr

from tai42_kit.llm import classifier, embedding, models
from tai42_kit.llm._secret_kwargs import KwargsCacheKey, unwrap_secret_kwargs
from tai42_kit.llm.call_settings import settings_for_call
from tai42_kit.llm.classifier import (
    ChoiceAnswer,
    ChoiceQuestion,
    ClassifyRequest,
    ClassifyResponse,
    NoulQuestion,
    ScoreQuestion,
)
from tai42_kit.llm.replay import ModelCallNotRecordedError, ReplayChatModelMixin, ReplayEmbeddingsMixin
from tai42_kit.llm.settings import ClassifierSettings, EmbeddingSettings, LLMSettings

from ._model_replay import files, read_json, set_replay

# (provider, fake module name, class attribute the branch imports)
_LLM_PROVIDERS = [
    ("anthropic", "langchain_anthropic", "ChatAnthropic"),
    ("mistral", "langchain_mistralai", "ChatMistralAI"),
    ("google", "langchain_google_genai", "ChatGoogleGenerativeAI"),
    ("xai", "langchain_xai", "ChatXAI"),
    ("ollama", "langchain_ollama", "ChatOllama"),
]

_EMBEDDING_PROVIDERS = [
    ("mistral", "langchain_mistralai", "MistralAIEmbeddings"),
    ("google", "langchain_google_genai", "GoogleGenerativeAIEmbeddings"),
    ("huggingface", "langchain_huggingface", "HuggingFaceEmbeddings"),
    ("ollama", "langchain_ollama", "OllamaEmbeddings"),
]


def _set_module_attr(monkeypatch, module_name: str, name: str, value: Any) -> None:
    """Expose ``value`` as ``module_name.name``, injecting the module when it is not installed."""
    try:
        with warnings.catch_warnings(action="ignore"):
            mod = importlib.import_module(module_name)
    except ModuleNotFoundError:
        mod = types.ModuleType(module_name)
        monkeypatch.setitem(sys.modules, module_name, mod)
    monkeypatch.setattr(mod, name, value, raising=False)


def _fake_messages_create(self, *, max_tokens: int, messages: list, model: str, top_k: int | None = None) -> None:
    """Stands in for the Anthropic SDK's messages call: its signature is what the kit reads."""


def _install_fake_backend(monkeypatch, module_name: str, class_name: str):
    """Inject (or extend) a fake provider module exposing a kwarg-capturing chat model class."""
    captured = {}

    class _FakeBackend(BaseModel):
        model_config = ConfigDict(extra="forbid")
        _is_fake: ClassVar[bool] = True

        model: str | None = None
        temperature: float | None = None
        num_predict: int | None = None
        reasoning: str | None = None
        client_kwargs: dict | None = None
        model_kwargs: dict | None = None
        # The connection fields of the providers this class stands in for, read by a build given ``model_kwargs``.
        base_url: str | None = None
        api_key: str | None = None
        anthropic_proxy: str | None = None
        client: Any = None
        async_client: Any = None
        client_args: dict | None = None
        http_client: Any = None
        http_async_client: Any = None
        sync_client_kwargs: dict | None = None
        async_client_kwargs: dict | None = None

        def __init__(self, **kwargs):
            captured.update(kwargs)
            super().__init__(**kwargs)

        # The hooks the kit asks a probe model which SDK call it will make.
        @property
        def _default_params(self) -> dict:
            return dict(self.model_kwargs or {})

        def _use_responses_api(self, payload: dict) -> bool:
            return False

        def _get_request_payload(self, messages: list) -> dict:
            return dict(self.model_kwargs or {})

    _set_module_attr(monkeypatch, module_name, class_name, _FakeBackend)
    messages = types.SimpleNamespace(create=_fake_messages_create)
    for module_name in ("anthropic", "anthropic.resources", "anthropic.resources.beta"):
        if module_name not in sys.modules:
            monkeypatch.setitem(sys.modules, module_name, types.ModuleType(module_name))
    _set_module_attr(monkeypatch, "anthropic.resources", "Messages", messages)
    _set_module_attr(monkeypatch, "anthropic.resources.beta", "Messages", messages)
    return captured


@pytest.mark.parametrize(("provider", "module_name", "class_name"), _LLM_PROVIDERS)
def test_build_llm_selects_provider_backend(monkeypatch, provider, module_name, class_name):
    captured = _install_fake_backend(monkeypatch, module_name, class_name)
    built = models._build_llm(provider, model="m", temperature=0.5)
    assert getattr(built, "_is_fake", False) is True
    assert captured == {"model": "m", "temperature": 0.5}


def test_build_llm_forwards_an_sdk_parameter_the_chat_model_does_not_declare(monkeypatch):
    captured = _install_fake_backend(monkeypatch, "langchain_anthropic", "ChatAnthropic")
    models._build_llm("anthropic", model="m", top_k=3)
    assert captured == {"model": "m", "model_kwargs": {"top_k": 3}}


def test_build_llm_refuses_a_name_neither_declared_nor_an_sdk_parameter(monkeypatch):
    captured = _install_fake_backend(monkeypatch, "langchain_anthropic", "ChatAnthropic")
    with pytest.raises(ValueError, match=r"anthropic: 'frobnicate', 'seed' cannot reach the provider"):
        models._build_llm("anthropic", model="m", seed=1, frobnicate=2)
    # Only the probe the kit asks which SDK call it makes was built; no model was returned.
    assert captured == {"model": "m", "model_kwargs": {"seed": 1, "frobnicate": 2}}


def test_build_llm_refuses_a_name_given_both_directly_and_in_model_kwargs(monkeypatch):
    _install_fake_backend(monkeypatch, "langchain_anthropic", "ChatAnthropic")
    with pytest.raises(
        ValueError, match=r"anthropic: 'top_k' and \"model_kwargs\['top_k'\]\" are the same setting given twice"
    ):
        models._build_llm("anthropic", model="m", top_k=3, model_kwargs={"top_k": 4})


def test_build_llm_mistral_forwards_any_undeclared_name(monkeypatch):
    captured = _install_fake_backend(monkeypatch, "langchain_mistralai", "ChatMistralAI")
    models._build_llm("mistral", model="m", frobnicate=2)
    assert captured == {"model": "m", "model_kwargs": {"frobnicate": 2}}


def test_build_llm_google_refuses_an_undeclared_name_and_its_unsent_model_kwargs(monkeypatch):
    captured = _install_fake_backend(monkeypatch, "langchain_google_genai", "ChatGoogleGenerativeAI")
    with pytest.raises(ValueError, match=r"google: 'frobnicate', 'model_kwargs' cannot reach the provider"):
        models._build_llm("google", model="m", frobnicate=2, model_kwargs={"x": 1})
    assert captured == {}


def _fake_parse_url_with_auth(url: str | None) -> tuple[str | None, dict[str, str] | None]:
    """Stands in for ``langchain_ollama._utils.parse_url_with_auth``: no credentials in the URL."""
    return url, None


def test_build_llm_ollama_maps_the_flat_settings(monkeypatch):
    captured = _install_fake_backend(monkeypatch, "langchain_ollama", "ChatOllama")
    if "langchain_ollama._utils" not in sys.modules:
        monkeypatch.setitem(sys.modules, "langchain_ollama._utils", types.ModuleType("langchain_ollama._utils"))
    _set_module_attr(monkeypatch, "langchain_ollama._utils", "parse_url_with_auth", _fake_parse_url_with_auth)
    models._build_llm("ollama", model="m", max_tokens=8, timeout=9, api_key="k", reasoning_effort="low")
    assert captured == {
        "model": "m",
        "num_predict": 8,
        "reasoning": "low",
        "client_kwargs": {"timeout": 9, "headers": {"authorization": "Bearer k"}},
    }


def test_build_llm_ollama_refuses_an_undeclared_name(monkeypatch):
    captured = _install_fake_backend(monkeypatch, "langchain_ollama", "ChatOllama")
    with pytest.raises(ValueError, match=r"ollama: 'n' cannot reach the provider"):
        models._build_llm("ollama", model="m", n=2)
    assert captured == {}


def test_build_llm_ollama_refuses_a_setting_given_under_both_names(monkeypatch):
    captured = _install_fake_backend(monkeypatch, "langchain_ollama", "ChatOllama")
    with pytest.raises(ValueError, match=r"ollama: 'max_tokens' and 'num_predict' are the same setting given twice"):
        models._build_llm("ollama", model="m", max_tokens=8, num_predict=9)
    with pytest.raises(
        ValueError, match=r"ollama: 'timeout' and \"client_kwargs\['timeout'\]\" are the same setting given twice"
    ):
        models._build_llm("ollama", model="m", timeout=9, client_kwargs={"timeout": 3})
    assert captured == {}


def _fake_chat_completion(
    self,
    messages: list,
    *,
    model: str | None = None,
    stream: bool = False,
    max_tokens: int | None = None,
    n: int | None = None,
    seed: int | None = None,
    temperature: float | None = None,
    top_p: float | None = None,
) -> None:
    """Stands in for ``huggingface_hub.InferenceClient.chat_completion``: its signature is what the kit reads."""


def _install_fake_huggingface(monkeypatch):
    """Inject fake ``ChatHuggingFace`` / ``HuggingFaceEndpoint`` / ``InferenceClient`` recording the build."""
    captured: dict[str, dict] = {}

    class _FakeEndpoint:
        def __init__(self, **kwargs):
            captured["endpoint"] = kwargs

    class _FakeChat:
        def __init__(self, **kwargs):
            captured["chat"] = kwargs
            self._is_fake = True

    _set_module_attr(monkeypatch, "langchain_huggingface", "ChatHuggingFace", _FakeChat)
    _set_module_attr(monkeypatch, "langchain_huggingface", "HuggingFaceEndpoint", _FakeEndpoint)
    _set_module_attr(
        monkeypatch, "huggingface_hub", "InferenceClient", types.SimpleNamespace(chat_completion=_fake_chat_completion)
    )
    return captured, _FakeEndpoint


_CLEARED_SAMPLING = {"temperature": None, "top_p": None, "typical_p": None}


def test_build_llm_huggingface_wraps_a_hosted_endpoint(monkeypatch):
    captured, endpoint_cls = _install_fake_huggingface(monkeypatch)
    built: Any = models._build_llm(
        "huggingface", model="org/m", api_key="tok", timeout=9, max_tokens=8, temperature=0.5, top_p=0.4, seed=7
    )
    assert getattr(built, "_is_fake", False) is True
    assert captured["endpoint"] == {
        "repo_id": "org/m",
        "huggingfacehub_api_token": "tok",
        "timeout": 9,
        **_CLEARED_SAMPLING,
    }
    chat = captured["chat"]
    assert isinstance(chat.pop("llm"), endpoint_cls)
    assert chat == {"model_kwargs": {"temperature": 0.5, "top_p": 0.4, "seed": 7}}
    assert built.max_tokens == 8


def test_build_llm_huggingface_sends_the_key_to_a_base_url_as_a_bearer_header(monkeypatch):
    captured, _ = _install_fake_huggingface(monkeypatch)
    built: Any = models._build_llm("huggingface", model="org/m", base_url="https://x.endpoints.example", api_key="tok")
    assert captured["endpoint"] == {
        "endpoint_url": "https://x.endpoints.example",
        "server_kwargs": {"headers": {"authorization": "Bearer tok"}},
        **_CLEARED_SAMPLING,
    }
    assert built.max_tokens is None


def test_build_llm_huggingface_base_url_selects_the_endpoint_url(monkeypatch):
    captured, _ = _install_fake_huggingface(monkeypatch)
    models._build_llm("huggingface", model="org/m", base_url="http://127.0.0.1:8080")
    assert captured["endpoint"] == {"endpoint_url": "http://127.0.0.1:8080", **_CLEARED_SAMPLING}


def test_build_llm_huggingface_refuses_a_name_the_chat_completion_does_not_take(monkeypatch):
    captured, _ = _install_fake_huggingface(monkeypatch)
    with pytest.raises(ValueError, match=r"huggingface: 'api_version', 'top_k' cannot reach the provider"):
        models._build_llm("huggingface", model="org/m", top_k=2, api_version="v1")
    assert captured == {}


def test_build_llm_openai_branch_builds_real_chatopenai():
    from langchain_openai import ChatOpenAI

    built = models._build_llm("openai", model="gpt-4o", api_key="sk-test")
    assert isinstance(built, ChatOpenAI)


def test_build_llm_openai_streams_usage_under_a_base_url():
    built: Any = models._build_llm("openai", model="gpt-4o", api_key="sk-test", base_url="http://models.test/v1")
    assert built.stream_usage is True


@pytest.mark.parametrize("stream_usage", [False, True])
def test_build_llm_openai_keeps_the_callers_stream_usage(stream_usage: bool):
    built: Any = models._build_llm(
        "openai", model="gpt-4o", api_key="sk-test", base_url="http://models.test/v1", stream_usage=stream_usage
    )
    assert built.stream_usage is stream_usage


def _assert_replays(built: Any, vendor: type, mixin: type, hooks: tuple[str, ...]) -> None:
    assert isinstance(built, vendor)
    assert type(built) is not vendor
    assert [getattr(type(built), hook) for hook in hooks] == [getattr(mixin, hook) for hook in hooks]


_CHAT_HOOKS = ("_generate", "_agenerate", "_stream", "_astream")
_EMBEDDING_HOOKS = ("embed_documents", "aembed_documents", "embed_query", "aembed_query")


@pytest.mark.parametrize(("provider", "module_name", "class_name"), _LLM_PROVIDERS)
def test_build_llm_in_a_replay_mode_answers_from_recordings(monkeypatch, tmp_path, provider, module_name, class_name):
    captured = _install_fake_backend(monkeypatch, module_name, class_name)
    set_replay(monkeypatch, "record", tmp_path)
    built = models._build_llm(provider, model="m", temperature=0.5)
    _assert_replays(built, getattr(sys.modules[module_name], class_name), ReplayChatModelMixin, _CHAT_HOOKS)
    assert captured == {"model": "m", "temperature": 0.5}


def test_build_llm_huggingface_in_a_replay_mode_answers_from_recordings(monkeypatch, tmp_path):
    _install_fake_huggingface(monkeypatch)
    set_replay(monkeypatch, "record", tmp_path)
    built: Any = models._build_llm("huggingface", model="org/m", max_tokens=8)
    vendor = sys.modules["langchain_huggingface"].ChatHuggingFace
    _assert_replays(built, vendor, ReplayChatModelMixin, _CHAT_HOOKS)
    assert built.max_tokens == 8


def test_build_llm_openai_in_a_replay_mode_answers_from_recordings(monkeypatch, tmp_path):
    from langchain_openai import ChatOpenAI

    set_replay(monkeypatch, "record", tmp_path)
    built = models._build_llm("openai", model="gpt-4o", api_key="sk-test")
    _assert_replays(built, ChatOpenAI, ReplayChatModelMixin, _CHAT_HOOKS)


def test_build_llm_unsupported_provider_raises():
    with pytest.raises(ValueError, match="Unsupported chat model provider"):
        models._build_llm("nope")


_HELD_KEY = "held-key-0123456789"
_GIVEN = "given-value"


def _chat_refusal(provider: str, given: dict[str, Any]) -> str:
    """The refusal of ``given`` over a deployment of ``provider`` whose key is set, which shows no value of either."""
    deployment = LLMSettings(model="held-model", api_key=SecretStr(_HELD_KEY))
    with pytest.MonkeyPatch.context() as env:
        env.setenv("LLM_PROVIDER_LLM", provider)
        with pytest.raises(ValueError) as raised:  # noqa: PT011 - the whole text is read below and by each caller
            models.get_llm(provider, **settings_for_call(provider, deployment, given))
    refusal = str(raised.value)
    assert type(raised.value) is ValueError
    assert not [shown for shown in (_HELD_KEY[:8], _HELD_KEY[-8:], _GIVEN, "held-model") if shown in refusal]
    return refusal


@pytest.mark.parametrize(
    ("provider", "given", "refusal"),
    [
        ("google", {"temperature": 99.0}, "google: temperature: its value is refused"),
        ("google", {"top_p": 99.0}, "google: top_p: its value is refused"),
        (
            "openai",
            {"temperature": _GIVEN},
            "openai: temperature: Input should be a valid number, unable to parse string as a number",
        ),
        (
            "anthropic",
            {"base_url": [_GIVEN]},
            "anthropic: base_url: Input should be a valid string",
        ),
        (
            "ollama",
            {"max_tokens": _GIVEN},
            "ollama: max_tokens: Input should be a valid integer, unable to parse string as an integer",
        ),
        ("huggingface", {"api_key": [_GIVEN]}, "huggingface: api_key: Input should be a valid string"),
        (
            "openai",
            {"openai_proxy": _GIVEN},
            "openai: the value of one of these settings is refused: api_key, model, openai_proxy",
        ),
    ],
)
def test_a_setting_the_library_refuses_is_named_and_no_value_is_shown(provider, given, refusal):
    assert _chat_refusal(provider, given) == refusal


@pytest.mark.parametrize("provider", ["anthropic", "mistral", "openai", "google", "xai", "ollama", "huggingface"])
@pytest.mark.parametrize("misshapen", [[_GIVEN], [1], _GIVEN, 1, True])
def test_model_kwargs_that_are_no_object_are_refused_by_name(provider, misshapen):
    refusal = _chat_refusal(provider, {"model_kwargs": misshapen})
    assert refusal == f"{provider}: model_kwargs: must be an object of settings by their names"


@pytest.mark.parametrize(
    ("provider", "given", "refusal"),
    [
        ("openai", {"model": [_GIVEN]}, "openai: model: its value is refused"),
        (
            "huggingface",
            {"model": [_GIVEN]},
            "huggingface: the value of one of these settings is refused: api_key, model",
        ),
        ("google", {"media_resolution": [_GIVEN]}, "google: media_resolution: its value is refused"),
        ("ollama", {"client_kwargs": [_GIVEN]}, "ollama: client_kwargs: its value is refused"),
        ("ollama", {"base_url": [_GIVEN]}, "ollama: base_url: its value is refused"),
        ("openai", {"http_client": 1}, "openai: http_client: its value is refused"),
        (
            "openai",
            {"base_url": "http://host:port"},
            "openai: the value of one of these settings is refused: api_key, base_url, model",
        ),
    ],
)
def test_a_value_the_library_fails_on_is_refused_by_name(provider, given, refusal):
    assert _chat_refusal(provider, given) == refusal


@pytest.mark.parametrize(
    ("provider", "deployment"),
    [("openai", LLMSettings()), ("openai", EmbeddingSettings()), ("typesafe", ClassifierSettings())],
)
def test_settings_that_name_the_provider_are_refused(provider, deployment):
    with pytest.raises(ValueError, match=f"^{provider}: provider: is not a setting of the model; "):
        settings_for_call(provider, deployment, {"provider": "google"})


def test_system_prompt_cache_mark_marks_only_a_marking_provider():
    # A provider that takes an explicit system-prompt breakpoint returns the mark kwargs.
    assert models.system_prompt_cache_mark("anthropic") == {"cache_control": {"type": "ephemeral"}}
    # Every provider that caches without a mark (or does not) returns None.
    for provider in ("mistral", "openai", "google", "xai", "ollama", "huggingface"):
        assert models.system_prompt_cache_mark(provider) is None


def test_system_prompt_cache_mark_unsupported_provider_raises():
    with pytest.raises(ValueError, match="Unsupported chat model provider"):
        models.system_prompt_cache_mark("nope")


def test_system_prompt_cache_mark_is_the_exact_block_build_system_message_accepts():
    from langchain_core.messages import SystemMessage

    from tai42_kit.llm.runtime import build_system_message

    mark = models.system_prompt_cache_mark("anthropic")
    message = build_system_message("you are a helper", mark)
    assert isinstance(message, SystemMessage)
    assert message.content == [{"type": "text", "text": "you are a helper", "cache_control": {"type": "ephemeral"}}]


def test_get_llm_async_offloads_to_thread(monkeypatch):
    models._cached_llm.cache_clear()
    sentinel = object()
    monkeypatch.setattr(models, "_build_llm", lambda provider, **kw: sentinel)
    out = asyncio.run(models.get_llm_async("openai", model="m"))
    assert out is sentinel


def test_unwrap_secret_kwargs_reveals_only_secrets():
    out = unwrap_secret_kwargs({"api_key": SecretStr("sk-x"), "model": "m", "n": 3})
    assert out == {"api_key": "sk-x", "model": "m", "n": 3}
    assert not isinstance(out["api_key"], SecretStr)


def test_cache_key_masks_secret_with_sha256_digest():
    key = KwargsCacheKey({"api_key": SecretStr("sk-secret"), "model": "m"})
    # No plaintext in the key string; the secret appears only as its digest.
    assert "sk-secret" not in key._key
    assert hashlib.sha256(b"sk-secret").hexdigest() in key._key
    # The original kwargs are carried untouched (secret still wrapped) so the
    # constructor seam — not the key — reveals it.
    assert isinstance(key.kwargs["api_key"], SecretStr)


def test_cache_key_equality_follows_secret_plaintext():
    a = KwargsCacheKey({"api_key": SecretStr("sk-1"), "model": "m"})
    b = KwargsCacheKey({"model": "m", "api_key": SecretStr("sk-1")})  # reordered
    c = KwargsCacheKey({"api_key": SecretStr("sk-2"), "model": "m"})
    assert a == b
    assert hash(a) == hash(b)
    assert a != c


def test_get_llm_unwraps_secretstr_api_key(monkeypatch):
    # A SecretStr api_key (as it arrives from settings.model_dump) must reach
    # the provider as plaintext, not a SecretStr.
    models._cached_llm.cache_clear()
    captured: dict = {}

    def _capture(provider, **kw):
        captured.update(kw)
        return object()

    monkeypatch.setattr(models, "_build_llm", _capture)
    models.get_llm("openai", model="m", api_key=SecretStr("sk-secret"))
    assert captured["api_key"] == "sk-secret"
    assert not isinstance(captured["api_key"], SecretStr)


def test_get_embedding_unwraps_secretstr_api_key(monkeypatch):
    embedding._cached_embedding.cache_clear()
    captured: dict = {}

    def _capture(provider, **kw):
        captured.update(kw)
        return object()

    monkeypatch.setattr(embedding, "_build_embedding", _capture)
    embedding.get_embedding("openai", model="e", api_key=SecretStr("sk-secret"))
    assert captured["api_key"] == "sk-secret"
    assert not isinstance(captured["api_key"], SecretStr)


def _fake_sentence_transformer_init(
    self,
    model_name_or_path: str | None = None,
    *,
    token: str | None = None,
    truncate_dim: int | None = None,
    backend: str = "torch",
    processor_kwargs: dict | None = None,
    model_kwargs: dict | None = None,
) -> None:
    """Stands in for ``SentenceTransformer.__init__``: its signature is what the kit reads."""


@pytest.mark.parametrize(("provider", "module_name", "class_name"), _EMBEDDING_PROVIDERS)
def test_build_embedding_selects_provider_backend(monkeypatch, provider, module_name, class_name):
    loader = types.SimpleNamespace(__init__=_fake_sentence_transformer_init)
    _set_module_attr(monkeypatch, "sentence_transformers", "SentenceTransformer", loader)
    captured = _install_fake_backend(monkeypatch, module_name, class_name)
    monkeypatch.setenv("USE_HUB_KERNELS", "NO")
    built = embedding._build_embedding(provider, model="e")
    assert getattr(built, "_is_fake", False) is True
    assert captured == {"model": "e"}


def test_build_embedding_openai_branch_builds_real():
    from langchain_openai import OpenAIEmbeddings

    built = embedding._build_embedding("openai", model="text-embedding-3-small", api_key="sk-test")
    assert isinstance(built, OpenAIEmbeddings)


@pytest.mark.parametrize(("provider", "module_name", "class_name"), _EMBEDDING_PROVIDERS)
def test_build_embedding_in_a_replay_mode_answers_from_recordings(
    monkeypatch, tmp_path, provider, module_name, class_name
):
    loader = types.SimpleNamespace(__init__=_fake_sentence_transformer_init)
    _set_module_attr(monkeypatch, "sentence_transformers", "SentenceTransformer", loader)
    _install_fake_backend(monkeypatch, module_name, class_name)
    set_replay(monkeypatch, "record", tmp_path)
    built = embedding._build_embedding(provider, model="e")
    _assert_replays(built, getattr(sys.modules[module_name], class_name), ReplayEmbeddingsMixin, _EMBEDDING_HOOKS)


def test_build_embedding_openai_in_a_replay_mode_answers_from_recordings(monkeypatch, tmp_path):
    from langchain_openai import OpenAIEmbeddings

    set_replay(monkeypatch, "record", tmp_path)
    built = embedding._build_embedding("openai", model="text-embedding-3-small", api_key="sk-test")
    _assert_replays(built, OpenAIEmbeddings, ReplayEmbeddingsMixin, _EMBEDDING_HOOKS)


_OPENAI_SHAPE = {"check_embedding_ctx_length": True, "embedding_ctx_length": 8191, "tiktoken_enabled": True}


@pytest.mark.parametrize(
    ("settings", "recorded"),
    [
        ({"dimensions": 256}, {"dimensions": 256}),
        ({"embedding_ctx_length": 16}, {"embedding_ctx_length": 16}),
        ({"check_embedding_ctx_length": False}, {"check_embedding_ctx_length": False}),
        ({"tiktoken_enabled": False}, {"tiktoken_enabled": False}),
        ({"tiktoken_model_name": "other"}, {"tiktoken_model_name": "other"}),
        ({"allowed_special": "all"}, {"allowed_special": "all"}),
        ({"allowed_special": {"<b>", "<a>"}}, {"allowed_special": ["<a>", "<b>"]}),
        ({"extra_body": {"input_type": "query"}}, {"model_kwargs.extra_body": {"input_type": "query"}}),
        ({"max_retries": 1, "extra_headers": {"x-key": "secret"}}, {}),
    ],
)
def test_an_openai_embedding_recording_names_what_shapes_the_vectors(monkeypatch, tmp_path, settings, recorded):
    set_replay(monkeypatch, "replay", tmp_path)
    built = embedding._build_embedding("openai", model="text-embedding-3-small", api_key="sk-test", **settings)
    with pytest.raises(ModelCallNotRecordedError):
        built.embed_query("a")
    (path,) = files(tmp_path)
    assert read_json(path)["settings"] == _OPENAI_SHAPE | recorded


def test_an_ollama_embedding_recording_names_the_vector_size_and_context(monkeypatch, tmp_path):
    class _Vendor(BaseModel):
        model: str
        dimensions: int | None = None
        num_ctx: int | None = None
        num_gpu: int | None = None

    _set_module_attr(monkeypatch, "langchain_ollama", "OllamaEmbeddings", _Vendor)
    set_replay(monkeypatch, "replay", tmp_path)
    built = embedding._build_embedding("ollama", model="m", dimensions=64, num_ctx=512, num_gpu=1)
    with pytest.raises(ModelCallNotRecordedError):
        built.embed_query("a")
    (path,) = files(tmp_path)
    assert read_json(path)["settings"] == {"dimensions": 64, "num_ctx": 512}


def test_a_google_embedding_recording_names_the_vector_size_and_task(monkeypatch, tmp_path):
    set_replay(monkeypatch, "replay", tmp_path)
    shape = {"output_dimensionality": 256, "task_type": "CLUSTERING"}
    built = embedding._build_embedding("google", model="e", google_api_key="k", **shape)
    with pytest.raises(ModelCallNotRecordedError):
        built.embed_query("a")
    (path,) = files(tmp_path)
    assert read_json(path)["settings"] == shape


def test_a_huggingface_embedding_recording_names_its_encoding_and_never_the_token(monkeypatch, tmp_path):
    loader = types.SimpleNamespace(__init__=_fake_sentence_transformer_init)
    _set_module_attr(monkeypatch, "sentence_transformers", "SentenceTransformer", loader)

    class _Vendor(BaseModel):
        model: str
        model_kwargs: dict = {}
        encode_kwargs: dict = {}
        query_encode_kwargs: dict = {}
        multi_process: bool = False

    _set_module_attr(monkeypatch, "langchain_huggingface", "HuggingFaceEmbeddings", _Vendor)
    set_replay(monkeypatch, "replay", tmp_path)
    built = embedding._build_embedding(
        "huggingface",
        model="org/m",
        api_key="secret",
        truncate_dim=64,
        encode_kwargs={"normalize_embeddings": True},
        multi_process=True,
        model_kwargs={
            "backend": "onnx",
            "processor_kwargs": {"model_max_length": 16, "token": "secret"},
            "model_kwargs": {"file_name": "small.onnx", "token": "secret"},
        },
    )
    with pytest.raises(ModelCallNotRecordedError):
        built.embed_query("a")
    (path,) = files(tmp_path)
    assert read_json(path)["settings"] == {
        "encode_kwargs": {"normalize_embeddings": True},
        "query_encode_kwargs": {},
        "multi_process": True,
        "model_kwargs.truncate_dim": 64,
        "model_kwargs.backend": "onnx",
        "model_kwargs.processor_kwargs.model_max_length": 16,
        "model_kwargs.model_kwargs.file_name": "small.onnx",
    }
    assert "secret" not in path.read_text(encoding="utf-8")


def test_build_embedding_unsupported_provider_raises():
    with pytest.raises(ValueError, match="Unsupported embedding model provider"):
        embedding._build_embedding("nope")


def test_get_embedding_async_offloads_to_thread(monkeypatch):
    embedding._cached_embedding.cache_clear()
    sentinel = object()
    monkeypatch.setattr(embedding, "_build_embedding", lambda provider, **kw: sentinel)
    out = asyncio.run(embedding.get_embedding_async("openai", model="e"))
    assert out is sentinel


# --- classifier factory --------------------------------------------------------
#
# Every provider's branch composes RunnableLambda(to-decision-request) | <the provider's decision
# model> | RunnableLambda(to-kit). The fake backend below stands in for the provider's class alone:
# the questions it receives and the response it returns are LangChain's own decision types.

# (provider, fake module name, class attribute the branch imports)
_CLASSIFIER_PROVIDERS = [
    ("typesafe", "langchain_typesafe", "TypeSafeClassifier"),
    ("openai", "langchain_openai.decisions", "OpenAIClassifier"),
    ("google", "langchain_google_genai.classifier", "GoogleGenAIClassifier"),
]


def _fake_answer(question):
    if question.type == "noul":
        return {"type": "noul", "noul": 0.75}
    if question.type == "choice":
        labels = list(question.criteria)
        share = 1.0 / len(labels)
        return {
            "type": "choice",
            "choice": labels[0],
            "probabilities": dict.fromkeys(labels, share),
            "confidence": 0.9,
        }
    levels = question.criteria
    share = 1.0 / len(levels)
    return {
        "type": "score",
        "score": 1.0,
        "legend": dict(enumerate(levels)),
        "probabilities": dict.fromkeys(range(len(levels)), share),
        "confidence": 0.8,
    }


def _install_fake_decision_model(monkeypatch, module_name, class_name):
    """Install ``module_name`` with ``class_name``, a fake decision model, so no provider package is needed.

    The returned map records the constructor's kwargs and the last request.
    """
    state = {"ctor_kwargs": {}, "request": None}

    class _FakeDecisionModel(Runnable):
        def __init__(self, **kwargs):
            state["ctor_kwargs"] = kwargs
            self.model = kwargs["model"]

        @override
        def invoke(self, input, config=None, **_):
            state["request"] = input
            return decisions.ClassifierResponse.model_validate(
                {
                    "model": self.model,
                    "answers": {name: _fake_answer(q) for name, q in input["questions"].items()},
                    "usage": state.get("usage", {"input_tokens": 3, "output_tokens": 5}),
                    "request_id": "req-fake",
                }
            )

        @override
        async def ainvoke(self, input, config=None, **_):
            return self.invoke(input, config)

    package = module_name.partition(".")[0]
    for name in dict.fromkeys((package, module_name)):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setattr(sys.modules[module_name], class_name, _FakeDecisionModel, raising=False)
    return state


def _sample_request():
    return ClassifyRequest(
        state={"events": ["a", "b"]},
        questions={
            "flag": NoulQuestion(instructions="Is this an alert?"),
            "lane": ChoiceQuestion(instructions="Which lane?", criteria={"events": "an event", "status": "a status"}),
            "severity": ScoreQuestion(instructions="How severe?", criteria=["low", "medium", "high"]),
        },
    )


@pytest.mark.parametrize(("provider", "module_name", "class_name"), _CLASSIFIER_PROVIDERS)
def test_build_classifier_composes_pipeline_and_validates_request(
    monkeypatch, provider, module_name, class_name, noop_monitoring
):
    state = _install_fake_decision_model(monkeypatch, module_name, class_name)
    built = classifier._build_classifier(provider, model="jev-latest")

    response = built.invoke(_sample_request())

    # The decision model received the request with state passed through and questions
    # validated into LangChain's question objects (not raw dicts).
    assert state["request"]["state"] == {"events": ["a", "b"]}
    assert isinstance(state["request"]["questions"]["flag"], decisions.Noul)
    assert isinstance(state["request"]["questions"]["lane"], decisions.Choice)
    assert isinstance(state["request"]["questions"]["severity"], decisions.Score)

    # The response is validated back into the kit contract.
    assert isinstance(response, ClassifyResponse)
    assert response.model == "jev-latest"
    assert response.answers["flag"].type == "noul"
    lane = response.answers["lane"]
    assert isinstance(lane, ChoiceAnswer)
    assert lane.choice == "events"
    assert response.answers["severity"].type == "score"
    assert response.usage.input_tokens == 3
    assert response.request_id == "req-fake"


@pytest.mark.parametrize(("provider", "module_name", "class_name"), _CLASSIFIER_PROVIDERS)
def test_build_classifier_pipeline_works_through_ainvoke(
    monkeypatch, provider, module_name, class_name, noop_monitoring
):
    _install_fake_decision_model(monkeypatch, module_name, class_name)
    built = classifier._build_classifier(provider, model="jev-latest")

    response = asyncio.run(built.ainvoke(_sample_request()))
    assert isinstance(response, ClassifyResponse)
    assert response.answers["flag"].type == "noul"


@pytest.mark.parametrize(("provider", "module_name", "class_name"), _CLASSIFIER_PROVIDERS)
def test_build_classifier_malformed_question_raises_loudly(
    monkeypatch, provider, module_name, class_name, noop_monitoring
):
    from pydantic import ValidationError

    _install_fake_decision_model(monkeypatch, module_name, class_name)
    built = classifier._build_classifier(provider, model="jev-latest")

    # A question whose dumped shape the question union cannot discriminate surfaces
    # loudly through the request adapter — never a silent drop.
    bad = ClassifyRequest.model_construct(
        state="s",
        questions={"q": NoulQuestion.model_construct(type="bogus", instructions="x", criteria=None)},
    )
    with pytest.raises(ValidationError):
        built.invoke(bad)


def test_a_response_with_no_usage_reports_none(monkeypatch, noop_monitoring):
    state = _install_fake_decision_model(monkeypatch, "langchain_typesafe", "TypeSafeClassifier")
    state["usage"] = None
    response = classifier._build_classifier("typesafe", model="jev-latest").invoke(_sample_request())
    assert response.usage == classifier.ClassifyUsage(input_tokens=None, output_tokens=None)


def test_a_choice_label_with_no_description_reaches_the_decision_model(monkeypatch, noop_monitoring):
    state = _install_fake_decision_model(monkeypatch, "langchain_typesafe", "TypeSafeClassifier")
    lane = ChoiceQuestion(instructions="Which lane?", criteria={"events": None, "status": None})
    classifier._build_classifier("typesafe", model="m").invoke(ClassifyRequest(state="s", questions={"lane": lane}))
    assert state["request"]["questions"]["lane"].criteria == {"events": None, "status": None}


def test_get_classifier_unwraps_secretstr_api_key(monkeypatch):
    state = _install_fake_decision_model(monkeypatch, "langchain_typesafe", "TypeSafeClassifier")
    classifier._cached_classifier.cache_clear()

    classifier.get_classifier("typesafe", model="jev-latest", api_key=SecretStr("sk-secret"))
    assert state["ctor_kwargs"]["api_key"] == "sk-secret"
    assert not isinstance(state["ctor_kwargs"]["api_key"], SecretStr)


def test_build_classifier_unsupported_provider_raises():
    with pytest.raises(ValueError, match="Unsupported classifier provider"):
        classifier._build_classifier("nope")


def test_get_classifier_async_offloads_to_thread(monkeypatch):
    classifier._cached_classifier.cache_clear()
    sentinel = object()
    monkeypatch.setattr(classifier, "_build_classifier", lambda provider, **kw: sentinel)
    out = asyncio.run(classifier.get_classifier_async("typesafe", model="jev-latest"))
    assert out is sentinel


@pytest.mark.parametrize(
    ("provider", "settings", "names"),
    [
        ("google", {"max_tokens": 1, "max_output_tokens": 2}, "'max_output_tokens' and 'max_tokens'"),
        ("openai", {"timeout": 1, "request_timeout": 2}, "'request_timeout' and 'timeout'"),
        (
            "openai",
            {"max_tokens": 1, "model_kwargs": {"max_completion_tokens": 2}},
            "'max_tokens' and \"model_kwargs\\['max_completion_tokens'\\]\"",
        ),
    ],
    ids=["google", "openai", "in-model_kwargs"],
)
@pytest.mark.filterwarnings(
    "ignore:Inheritance class AiohttpClientSession from ClientSession is discouraged"
    ":DeprecationWarning:google.genai._api_client"
)
def test_one_field_given_under_two_of_its_names_is_refused_naming_both(
    provider: str, settings: dict[str, Any], names: str
) -> None:
    with pytest.raises(ValueError, match=rf"^{provider}: {names} are the same setting given twice"):
        models._build_llm(provider, model="m", api_key="k", **settings)


@pytest.mark.parametrize("name", ["openai_api_base", "openai_api_key"])
def test_the_openai_connection_names_the_xai_client_never_reads_are_refused(name: str) -> None:
    with pytest.raises(ValueError, match=rf"^xai: '{name}' cannot reach the provider"):
        models._build_llm("xai", model="m", api_key="k", **{name: "http://127.0.0.1:1"})


def test_an_api_version_mistral_has_no_use_for_is_refused() -> None:
    with pytest.raises(ValueError, match=r"^mistral: 'api_version' cannot reach the provider"):
        models._build_llm("mistral", model="m", api_key="k", api_version="v9")
