"""The one check that a store can keep a thread of a name: each store answers for its own limit, nothing written."""

from __future__ import annotations

from typing import Any, ClassVar

import pytest

from tai42_kit.llm.checkpoint import (
    CheckpointProviderFacts,
    UnknownCheckpointProviderError,
    check_checkpoint_thread_name,
    register_checkpoint_provider,
)
from tai42_kit.llm.checkpoint.redis_thread_name import MAX_STORED_NAME_BYTES, CheckpointThreadNameError
from tai42_kit.settings import reset_all_settings

from .test_checkpoint_providers import _Hooks


@pytest.fixture
def short_names_store(restored_checkpoint_providers: Any) -> list[str]:
    """A registered store that keeps no name over three characters; the list of names it was asked about."""
    asked: list[str] = []

    @register_checkpoint_provider
    class ShortNames(_Hooks):
        name: ClassVar[str] = "short-names"
        facts: ClassVar[CheckpointProviderFacts] = CheckpointProviderFacts(
            durable=True, retention="sweep", channel_storage="per_checkpoint"
        )

        def check_thread_name(self, name: str) -> None:
            asked.append(name)
            if len(name) > 3:
                raise ValueError(f"{name!r} is too long")

    return asked


def test_the_store_named_answers_for_the_name(short_names_store: list[str]) -> None:
    check_checkpoint_thread_name("short-names", "abc")
    with pytest.raises(ValueError, match="'abcd' is too long"):
        check_checkpoint_thread_name("short-names", "abcd")
    assert short_names_store == ["abc", "abcd"]


def test_an_unnamed_store_is_the_deployments(short_names_store: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT", "short-names")
    reset_all_settings()
    try:
        with pytest.raises(ValueError, match="too long"):
            check_checkpoint_thread_name(None, "abcd")
    finally:
        monkeypatch.undo()
        reset_all_settings()
    assert short_names_store == ["abcd"]


def test_a_store_that_sets_no_limit_keeps_every_name() -> None:
    check_checkpoint_thread_name("memory", "x" * (MAX_STORED_NAME_BYTES * 4))


def test_the_redis_store_refuses_a_name_its_keys_cannot_hold() -> None:
    check_checkpoint_thread_name("redis", "a" * MAX_STORED_NAME_BYTES)
    with pytest.raises(CheckpointThreadNameError, match=f"{MAX_STORED_NAME_BYTES + 1} bytes"):
        check_checkpoint_thread_name("redis", "a" * (MAX_STORED_NAME_BYTES + 1))


def test_an_unknown_store_is_refused() -> None:
    with pytest.raises(UnknownCheckpointProviderError):
        check_checkpoint_thread_name("no-such-store", "abc")
