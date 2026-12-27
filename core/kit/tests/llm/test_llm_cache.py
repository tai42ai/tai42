"""Tests for the get_llm / get_embedding process caches.

Verify the caching contract: equal (provider, kwargs) returns the same built
instance (regardless of kwarg order), distinct kwargs build distinct instances,
and the builder is invoked exactly once per distinct key. ``_build_llm`` /
``_build_embedding`` are monkeypatched so no provider package or network is hit.
A built client belongs to the event loop that asked for it and to the settings it was
built under.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from pydantic import SecretStr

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


# (the factory module, its builder, its call, its async call, a provider it builds)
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

    async def on_a_loop() -> list[Any]:
        return [await get_async("p", model="m"), get("p", model="m"), await get_async("p", model="m")]

    first, second, off_loop = asyncio.run(on_a_loop()), asyncio.run(on_a_loop()), get("p", model="m")

    assert first[0] is first[1] is first[2]
    assert second[0] is second[1] is second[2]
    assert first[0] is not second[0]
    assert off_loop is get("p", model="m")
    assert off_loop is not first[0]
    assert off_loop is not second[0]


@pytest.mark.parametrize(("module", "builder", "get", "get_async"), _FACTORIES)
async def test_a_client_is_built_again_once_the_settings_are_reloaded(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    builder: str,
    get: Callable[..., Any],
    get_async: Callable[..., Awaitable[Any]],
) -> None:
    monkeypatch.setattr(module, builder, lambda provider, **kw: object())
    before = await get_async("p", model="m"), await asyncio.to_thread(get, "p", model="m")

    reset_all_settings()

    after = await get_async("p", model="m"), await asyncio.to_thread(get, "p", model="m")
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
