"""A door whose run writes state at its end, and the state store those updates go to."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

import pytest
from tai42_contract.interactions import DeferredBinding, deferred_binding_scope
from tai42_contract.states import StateAttach, StateBinding
from tai42_contract.template import TemplatedText
from tai42_contract.tools import get_run_delivery_id, tool_call_frame

from tai42_skeleton.interactions import run_completion

from ..._fakes.settled_attaches import settled
from ._another_driver import at_door

_BINDING = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".c"))])


@contextlib.contextmanager
def state_bound_door(name: str) -> Iterator[None]:
    """Start what runs inside at the door ``name``, which holds a state binding."""
    with at_door(name), tool_call_frame():
        run_id = get_run_delivery_id()
        assert run_id is not None
        with deferred_binding_scope(
            DeferredBinding(attaches=settled(_BINDING), run_input={}, door_id=name, run_delivery_id=run_id)
        ):
            yield


def updates_out_of_reach(monkeypatch: pytest.MonkeyPatch, times: int | None) -> list[Any]:
    """The state store refuses the first ``times`` updates, every one for ``None``; the ends updated from, in order."""
    updated_from: list[Any] = []

    async def _apply(_app: Any, _binding: Any, _input: Any, output: Any, *_args: Any, **_kwargs: Any) -> None:
        updated_from.append(output)
        if times is None or len(updated_from) <= times:
            raise ConnectionError("the state store is out of reach")

    monkeypatch.setattr(run_completion, "apply_binding_updates", _apply)
    return updated_from


__all__ = ["state_bound_door", "updates_out_of_reach"]
