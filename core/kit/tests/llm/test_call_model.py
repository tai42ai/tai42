"""A call's model is built whole under one configuration, whenever a live switch of the deployment falls."""

import asyncio
import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from tai42_kit.llm import call_model, call_settings
from tai42_kit.settings import reset_all_settings

type Build = tuple[str, dict[str, Any]]


@pytest.fixture
def select(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Switch the deployment's chat model to the one of a provider, its key and model named after it."""

    def switch(provider: str) -> None:
        monkeypatch.setenv("LLM_PROVIDER_LLM", provider)
        monkeypatch.setenv("LLM_MODEL", f"{provider}-model")
        monkeypatch.setenv("LLM_API_KEY", f"{provider}-key")
        reset_all_settings()

    return switch


def _builds_during(monkeypatch: pytest.MonkeyPatch, *steps: Callable[[], None]) -> list[Build]:
    """Record each chat build; the n-th one runs the n-th of ``steps`` before it answers with its own number."""
    builds: list[Build] = []
    left = list(steps)

    async def build(provider: str, **settings: Any) -> int:
        builds.append((provider, settings))
        if left:
            left.pop(0)()
        return len(builds)

    monkeypatch.setattr(call_model, "get_llm_async", build)
    return builds


def _of(build: Build) -> tuple[str, str, str]:
    """The provider, the model and the key of ``build``."""
    provider, settings = build
    return provider, settings["model"], settings["api_key"].get_secret_value()


_OPENAI = ("openai", "openai-model", "openai-key")
_ANTHROPIC = ("anthropic", "anthropic-model", "anthropic-key")


async def test_a_switch_during_the_build_builds_the_model_again_from_the_switched_settings(
    monkeypatch: pytest.MonkeyPatch, select: Callable[[str], None]
) -> None:
    select("openai")
    builds = _builds_during(monkeypatch, lambda: select("anthropic"))
    assert await call_model.chat_model_for_call(None, {}) == ("anthropic", 2)
    assert [_of(build) for build in builds] == [_OPENAI, _ANTHROPIC]


async def test_a_model_is_built_once_where_no_switch_falls_into_its_build(
    monkeypatch: pytest.MonkeyPatch, select: Callable[[str], None]
) -> None:
    select("openai")
    builds = _builds_during(monkeypatch)
    assert await call_model.chat_model_for_call(None, {}) == ("openai", 1)
    assert [_of(build) for build in builds] == [_OPENAI]


def _failing(error: Exception, *before: Callable[[], None]) -> Callable[[], None]:
    """A step of a build that runs ``before`` and fails with ``error``."""

    def step() -> None:
        for act in before:
            act()
        raise error

    return step


async def test_a_build_that_fails_under_a_switch_is_made_again_from_the_switched_settings(
    monkeypatch: pytest.MonkeyPatch, select: Callable[[str], None], caplog: pytest.LogCaptureFixture
) -> None:
    """The log names the provider and the error's type, not its text: a library's error quotes the settings."""
    caplog.set_level(logging.INFO, logger=call_model.__name__)
    select("openai")
    builds = _builds_during(monkeypatch, _failing(ValueError("openai-key"), lambda: select("anthropic")))
    assert await call_model.chat_model_for_call(None, {}) == ("anthropic", 2)
    assert [_of(build) for build in builds] == [_OPENAI, _ANTHROPIC]
    [line] = caplog.messages
    assert line.startswith("openai: ")
    assert "ValueError" in line
    assert "openai-key" not in line


async def test_a_build_that_fails_with_no_switch_raises_its_error_after_one_build(
    monkeypatch: pytest.MonkeyPatch, select: Callable[[str], None]
) -> None:
    select("openai")
    error = ValueError("no key")
    builds = _builds_during(monkeypatch, _failing(error))
    with pytest.raises(ValueError, match="no key") as raised:
        await call_model.chat_model_for_call(None, {})
    assert raised.value is error
    assert [_of(build) for build in builds] == [_OPENAI]


async def test_a_switch_to_settings_whose_build_fails_raises_that_builds_error(
    monkeypatch: pytest.MonkeyPatch, select: Callable[[str], None]
) -> None:
    select("openai")
    builds = _builds_during(
        monkeypatch, _failing(ValueError("first"), lambda: select("anthropic")), _failing(ValueError("second"))
    )
    with pytest.raises(ValueError, match="second"):
        await call_model.chat_model_for_call(None, {})
    assert [_of(build) for build in builds] == [_OPENAI, _ANTHROPIC]


async def test_the_model_is_built_until_no_switch_falls_into_the_merge_or_the_build(
    monkeypatch: pytest.MonkeyPatch, select: Callable[[str], None]
) -> None:
    """One switch falls while the first merge waits for its thread, another into the second build."""
    hop = asyncio.to_thread
    left = [lambda: select("anthropic")]

    async def switching_hop(function: Callable[..., Any], *args: Any) -> Any:
        if left:
            left.pop()()
        return await hop(function, *args)

    select("openai")
    monkeypatch.setattr(call_settings, "asyncio", SimpleNamespace(to_thread=switching_hop))
    builds = _builds_during(monkeypatch, lambda: None, lambda: select("openai"))
    assert await call_model.chat_model_for_call(None, {}) == ("openai", 3)
    assert [_of(build) for build in builds] == [_OPENAI, _ANTHROPIC, _OPENAI]
