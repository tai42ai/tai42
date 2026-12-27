"""The store a model call's thread is opened in: the deployment's address reaches its own store and no other."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_kit.llm.checkpoint import checkpoint_registry as registry_module
from tai42_kit.llm.checkpoint.checkpoint_registry import CheckpointRegistry
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.operations.model_call.thread_store import thread_saver

_ADDRESS = "postgresql://user:hidden@own.example/db"


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, str | None]]]:
    """The stores opened by a deployment on Postgres at ``_ADDRESS``, each as its provider and address."""
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT", "postgres")
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_CONN_STRING", _ADDRESS)
    reset_all_settings()
    stores: list[tuple[str, str | None]] = []

    async def _create(provider: str, conn_string: str | None) -> tuple[str, None]:
        stores.append((provider, conn_string))
        return provider, None

    monkeypatch.setattr(registry_module, "create_checkpoint_resource", _create)
    monkeypatch.setattr(registry_module, "get_saver_from_resource", lambda provider, resource: resource)
    yield stores
    reset_all_settings()


async def test_a_call_naming_another_store_never_carries_the_deployments_address(
    opened: list[tuple[str, str | None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = CheckpointRegistry()
    monkeypatch.setattr("tai42_skeleton.operations.model_call.thread_store.checkpoint_registry", lambda: registry)
    await thread_saver("redis")
    await thread_saver("postgres")
    assert opened == [("redis", None), ("postgres", _ADDRESS)]


async def test_a_refused_store_never_speaks_the_deployments_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT", "postgres")
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_CONN_STRING", _ADDRESS)
    reset_all_settings()
    registry = CheckpointRegistry()
    monkeypatch.setattr("tai42_skeleton.operations.model_call.thread_store.checkpoint_registry", lambda: registry)
    try:
        with pytest.raises(ValueError, match="sqlite") as raised:
            await thread_saver("sqlite")
        assert _ADDRESS not in str(raised.value)
    finally:
        await registry.close_all()
        reset_all_settings()
