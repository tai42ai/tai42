"""A loop's release and its end let go what the kit's llm module keeps for that loop."""

from __future__ import annotations

import gc
import weakref
from collections.abc import Callable
from typing import Any

import pytest

from tai42_kit.backend import PrivateLoop
from tai42_kit.clients import connection_scope
from tai42_kit.llm import checkpoint_registry, classifier, embedding, models
from tai42_kit.loop_bound import release_loop_bound_resources


async def test_the_checkpoint_registry_is_released():
    checkpoints = checkpoint_registry()
    await checkpoints.get_checkpointer("memory", None)
    assert checkpoints.has_live_resources is True

    await release_loop_bound_resources()

    assert checkpoints.has_live_resources is False
    rebuilt = checkpoint_registry()
    await rebuilt.get_checkpointer("memory", None)
    assert rebuilt.has_live_resources is True

    await release_loop_bound_resources()

    assert rebuilt.has_live_resources is False


class _Client:
    """Stands in for a built client; an ``object()`` takes no weak reference."""


@pytest.mark.parametrize("scope", [None, "a"])
@pytest.mark.parametrize(
    ("module", "builder", "get"),
    [
        pytest.param(models, "_build_llm", models.get_llm_async, id="chat"),
        pytest.param(embedding, "_build_embedding", embedding.get_embedding_async, id="embedding"),
        pytest.param(classifier, "_build_classifier", classifier.get_classifier_async, id="classifier"),
    ],
)
def test_a_closed_loops_clients_are_let_go(
    monkeypatch: pytest.MonkeyPatch, module: Any, builder: str, get: Callable[..., Any], scope: str | None
) -> None:
    monkeypatch.setattr(module, builder, lambda provider, **kw: _Client())

    async def built() -> weakref.ref[_Client]:
        connection_scope.set(scope)
        return weakref.ref(await get("typesafe" if module is classifier else "openai", model="m"))

    loop = PrivateLoop()
    client = loop.run(built())
    gc.collect()
    assert client() is not None

    loop.close()
    gc.collect()
    assert client() is None
