"""Tests for the get_llm / get_embedding process caches.

Verify the caching contract: equal (provider, kwargs) returns the same built
instance (regardless of kwarg order), distinct kwargs build distinct instances,
and the builder is invoked exactly once per distinct key. ``_build_llm`` /
``_build_embedding`` are monkeypatched so no provider package or network is hit.
A built client belongs to the event loop and the connection scope it was asked for under, and
to the settings it was built under.
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from pydantic import SecretStr

from tai42_kit.clients import connection_scope
from tai42_kit.llm import classifier, embedding, models
from tai42_kit.settings import reset_all_settings


def test_get_llm_same_kwargs_builds_once(monkeypatch):
    models._cached_llm.cache_clear()
    calls = []
    monkeypatch.setattr(models, "_build_llm", lambda provider, **kw: calls.append((provider, kw)) or object())

    a = models.get_llm("openai", model="m", temperature=0.0)
    b = models.get_llm("openai", temperature=0.0, model="m")  # kwargs reordered

    assert a is b
    assert len(calls) == 1  # cache hit on the reordered call


def test_get_llm_distinct_kwargs_build_distinct(monkeypatch):
    models._cached_llm.cache_clear()
    monkeypatch.setattr(models, "_build_llm", lambda provider, **kw: object())

    a = models.get_llm("openai", model="m", temperature=0.0)
    b = models.get_llm("openai", model="m", temperature=0.7)

    assert a is not b


def test_get_llm_distinct_provider_builds_distinct(monkeypatch):
    models._cached_llm.cache_clear()
    monkeypatch.setattr(models, "_build_llm", lambda provider, **kw: object())

    assert models.get_llm("openai", model="m") is not models.get_llm("mistral", model="m")


def test_get_llm_same_secret_hits_cache(monkeypatch):
    models._cached_llm.cache_clear()
    calls = []
    monkeypatch.setattr(models, "_build_llm", lambda provider, **kw: calls.append(1) or object())

    a = models.get_llm("openai", model="m", api_key=SecretStr("sk-x"))
    b = models.get_llm("openai", model="m", api_key=SecretStr("sk-x"))
    c = models.get_llm("openai", model="m", api_key=SecretStr("sk-other"))

    assert a is b  # equal secrets key the same cache entry
    assert c is not a  # a different secret splits the key
    assert len(calls) == 2


def test_get_llm_kwargs_reach_builder_without_json_roundtrip(monkeypatch):
    models._cached_llm.cache_clear()
    captured: dict = {}

    def _capture(provider, **kw):
        captured.update(kw)
        return object()

    monkeypatch.setattr(models, "_build_llm", _capture)
    models.get_llm("openai", model="m", stop=("a", "b"))
    # The builder receives the caller's original kwargs: the tuple stays a
    # tuple instead of coming back as a list from a JSON round trip.
    assert captured["stop"] == ("a", "b")
    assert isinstance(captured["stop"], tuple)


def test_get_embedding_same_kwargs_builds_once(monkeypatch):
    embedding._cached_embedding.cache_clear()
    calls = []
    monkeypatch.setattr(embedding, "_build_embedding", lambda provider, **kw: calls.append(1) or object())

    a = embedding.get_embedding("openai", model="e")
    b = embedding.get_embedding("openai", model="e")

    assert a is b
    assert len(calls) == 1


def test_get_classifier_same_kwargs_builds_once(monkeypatch):
    classifier._cached_classifier.cache_clear()
    calls = []
    monkeypatch.setattr(
        classifier, "_build_classifier", lambda provider, **kw: calls.append((provider, kw)) or object()
    )

    a = classifier.get_classifier("typesafe", model="jev-latest", timeout=5)
    b = classifier.get_classifier("typesafe", timeout=5, model="jev-latest")  # kwargs reordered

    assert a is b
    assert len(calls) == 1  # cache hit on the reordered call


def test_get_classifier_distinct_kwargs_build_distinct(monkeypatch):
    classifier._cached_classifier.cache_clear()
    monkeypatch.setattr(classifier, "_build_classifier", lambda provider, **kw: object())

    a = classifier.get_classifier("typesafe", model="jev-latest")
    b = classifier.get_classifier("typesafe", model="jev-2")

    assert a is not b


def test_get_classifier_same_secret_hits_cache(monkeypatch):
    classifier._cached_classifier.cache_clear()
    calls = []
    monkeypatch.setattr(classifier, "_build_classifier", lambda provider, **kw: calls.append(1) or object())

    a = classifier.get_classifier("typesafe", model="jev-latest", api_key=SecretStr("sk-x"))
    b = classifier.get_classifier("typesafe", model="jev-latest", api_key=SecretStr("sk-x"))
    c = classifier.get_classifier("typesafe", model="jev-latest", api_key=SecretStr("sk-other"))

    assert a is b  # equal secrets key the same cache entry
    assert c is not a  # a different secret splits the key
    assert len(calls) == 2


def _provider_of(module: Any) -> str:
    return "typesafe" if module is classifier else "openai"


# (the factory module, its builder, its call, its async call)
_FACTORIES: list[Any] = [
    pytest.param(models, "_build_llm", models.get_llm, models.get_llm_async, id="chat"),
    pytest.param(embedding, "_build_embedding", embedding.get_embedding, embedding.get_embedding_async, id="embedding"),
    pytest.param(
        classifier, "_build_classifier", classifier.get_classifier, classifier.get_classifier_async, id="classifier"
    ),
]


@pytest.mark.parametrize(("module", "builder", "get", "get_async"), _FACTORIES)
def test_each_event_loop_gets_its_own_client(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    builder: str,
    get: Callable[..., Any],
    get_async: Callable[..., Awaitable[Any]],
) -> None:
    monkeypatch.setattr(module, builder, lambda provider, **kw: object())
    provider = _provider_of(module)

    async def on_a_loop() -> list[Any]:
        return [await get_async(provider, model="m"), get(provider, model="m"), await get_async(provider, model="m")]

    first, second, off_loop = asyncio.run(on_a_loop()), asyncio.run(on_a_loop()), get(provider, model="m")

    assert first[0] is first[1] is first[2]
    assert second[0] is second[1] is second[2]
    assert first[0] is not second[0]
    assert off_loop is get(provider, model="m")
    assert off_loop is not first[0]
    assert off_loop is not second[0]


@contextmanager
def _under(scope: str | None) -> Iterator[None]:
    token = connection_scope.set(scope)
    try:
        yield
    finally:
        connection_scope.reset(token)


@pytest.mark.parametrize(("module", "builder", "get", "get_async"), _FACTORIES)
async def test_a_client_is_shared_only_within_one_connection_scope(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    builder: str,
    get: Callable[..., Any],
    get_async: Callable[..., Awaitable[Any]],
) -> None:
    monkeypatch.setattr(module, builder, lambda provider, **kw: object())
    provider = _provider_of(module)
    on_the_loop: list[Any] = []
    on_no_loop: list[Any] = []

    for scope in ("a", None, "b", "a", None, "b"):
        with _under(scope):
            on_the_loop.append(await get_async(provider, model="m"))
            assert get(provider, model="m") is on_the_loop[-1]
            on_no_loop.append(await asyncio.to_thread(get, provider, model="m"))

    for clients in (on_the_loop, on_no_loop):
        assert len({id(client) for client in clients}) == 3
        assert clients[:3] == clients[3:]


async def test_a_model_run_in_this_process_is_one_for_every_connection_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(embedding, "_build_embedding", lambda provider, **kw: object())

    plain = await embedding.get_embedding_async("huggingface", model="m")
    with _under("a"):
        assert await embedding.get_embedding_async("huggingface", model="m") is plain


@pytest.mark.parametrize(
    "settings",
    [{}, {"timeout": 5}, {"anthropic_proxy": "http://127.0.0.1:1"}],
    ids=["no timeout", "a timeout", "a proxy"],
)
def test_two_anthropic_models_share_no_http_client(settings: dict[str, Any]) -> None:
    def http_client(key: str) -> Any:
        llm: Any = models.get_llm("anthropic", model="m", api_key=key, **settings)
        assert llm._client is llm._client
        return llm._client._client

    assert http_client("a") is not http_client("b")


@pytest.mark.parametrize("scope", [None, "a"])
@pytest.mark.parametrize(("module", "builder", "get", "get_async"), _FACTORIES)
async def test_a_client_is_built_again_once_the_settings_are_reloaded(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    builder: str,
    get: Callable[..., Any],
    get_async: Callable[..., Awaitable[Any]],
    scope: str | None,
) -> None:
    monkeypatch.setattr(module, builder, lambda provider, **kw: object())
    provider = _provider_of(module)
    with _under(scope):
        before = await get_async(provider, model="m"), await asyncio.to_thread(get, provider, model="m")

        reset_all_settings()

        after = await get_async(provider, model="m"), await asyncio.to_thread(get, provider, model="m")
    assert before[0] is not after[0]
    assert before[1] is not after[1]


async def test_a_key_rotated_in_the_environment_is_used_after_a_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "key-1")
    first: Any = await models.get_llm_async("openai", model="m")
    monkeypatch.setenv("OPENAI_API_KEY", "key-2")

    reset_all_settings()

    second: Any = await models.get_llm_async("openai", model="m")
    assert first.openai_api_key.get_secret_value() == "key-1"
    assert second.openai_api_key.get_secret_value() == "key-2"


async def test_a_client_still_being_built_at_a_reload_is_not_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[object] = []

    def build(provider: str, **kw: Any) -> object:
        built.append(object())
        if len(built) == 1:
            reset_all_settings()
        return built[-1]

    monkeypatch.setattr(models, "_build_llm", build)
    assert await models.get_llm_async("p", model="m") is built[0]
    assert await models.get_llm_async("p", model="m") is built[1]


@pytest.mark.parametrize("settings", [{}, {"timeout": 5}], ids=["no timeout", "a timeout"])
def test_two_openai_clients_share_no_async_http_client(settings: dict[str, Any]) -> None:
    async def http_client() -> Any:
        llm: Any = await models.get_llm_async("openai", model="m", api_key="k", **settings)
        return llm.root_async_client._client

    assert asyncio.run(http_client()) is not asyncio.run(http_client())
