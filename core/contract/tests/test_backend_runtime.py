"""``BackendRuntime`` declaration surface: the host-agreed constants, the fleet-op effect
vocabulary a post-apply handler decides on, and the default bodies a binding either honors
or trips over.

Unlike a plain ABC stub, each default here carries a decision — a declaration
the binding did not implement must raise NAMING the class, and a runtime with no
cold stop must degrade to "keep draining" rather than to a crash — so the
defaults are exercised."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from typing import Self

import pytest
from pydantic import ValidationError

from tai42_contract.backend import (
    CONSUMING_RUNTIME,
    PROCESS_PRELUDE_ENV,
    Backend,
    BackendRuntime,
    ExecutionMode,
    FleetOpApplied,
    FleetOpEffect,
    ProcessPreludeRequired,
)


class _BareRuntime(BackendRuntime):
    """Declares nothing beyond the required ``from_args``, so every default body
    is reachable."""

    name = "bare"
    mode = ExecutionMode.on_loop

    @classmethod
    def from_args(cls, args: Sequence[str]) -> Self:
        return cls()


def test_from_args_is_the_only_abstract_member():
    # A binding that parses its own options satisfies the ABC; everything else
    # has a default, so an added member never breaks an external implementor.
    assert BackendRuntime.__abstractmethods__ == frozenset({"from_args"})
    _BareRuntime.from_args([])


def test_execution_mode_members():
    assert [m.value for m in ExecutionMode] == ["on_loop", "worker_thread", "inline"]


def test_consuming_runtime_is_the_manifest_export_name():
    # The CLI sniffs argv for this literal before the plugin module is imported.
    assert CONSUMING_RUNTIME == "worker"


def test_a_runtime_declares_no_process_prelude_by_default():
    assert _BareRuntime.from_args([]).process_prelude is None


def test_the_process_prelude_marker_is_the_env_the_entry_sets():
    assert PROCESS_PRELUDE_ENV == "TAI_PROCESS_PRELUDE"


def test_the_prelude_refusal_names_the_prelude_and_the_marker():
    refusal = ProcessPreludeRequired("engine.patch:apply")

    assert isinstance(refusal, RuntimeError)
    assert refusal.prelude == "engine.patch:apply"
    assert "'engine.patch:apply'" in str(refusal)
    assert PROCESS_PRELUDE_ENV in str(refusal)


def test_the_fleet_op_effects_are_the_registry_and_the_template_cache():
    assert {effect.value for effect in FleetOpEffect} == {"registry", "templates"}


def test_an_applied_op_carries_its_effects_and_budget_and_is_frozen():
    applied = FleetOpApplied(op="probe_op", effects=frozenset({FleetOpEffect.templates}), budget=12.5)

    assert applied.effects == {FleetOpEffect.templates}
    assert FleetOpApplied.model_validate_json(applied.model_dump_json()) == applied
    with pytest.raises(ValidationError):
        applied.op = "other"  # type: ignore[misc]


def test_an_applied_op_refuses_an_effect_outside_the_vocabulary():
    with pytest.raises(ValidationError):
        FleetOpApplied(op="probe_op", effects=frozenset({"cache"}), budget=1.0)  # type: ignore[arg-type]


def test_build_and_aclose_default_to_nothing():
    runtime = _BareRuntime()
    assert asyncio.run(runtime.build()) is None
    assert asyncio.run(runtime.aclose()) is None


def _call_run_on_loop(runtime: BackendRuntime) -> None:
    asyncio.run(runtime.run_on_loop())


def _read_drain_window(runtime: BackendRuntime) -> None:
    _ = runtime.drain_window


def _call_turn_over_pool(runtime: BackendRuntime) -> None:
    asyncio.run(runtime.turn_over_pool(reason="reload_config", budget=5.0))


_UNHONORED: list[tuple[Callable[[BackendRuntime], None], str]] = [
    (_call_run_on_loop, "mode=on_loop"),
    (BackendRuntime.run_blocking, "blocking mode"),
    (BackendRuntime.request_drain, "implements no request_drain: the host cannot ask its run body to return"),
    (_read_drain_window, "implements no drain_window: the host cannot bound its stop"),
    (_call_turn_over_pool, "pool turnover"),
]


@pytest.mark.parametrize(("call", "expected"), _UNHONORED)
def test_unhonored_declaration_raises_naming_the_class(call: Callable[[BackendRuntime], None], expected: str) -> None:
    runtime = _BareRuntime()
    with pytest.raises(NotImplementedError, match=expected) as exc:
        call(runtime)
    assert "_BareRuntime" in str(exc.value)


def test_default_request_terminate_keeps_draining(caplog: pytest.LogCaptureFixture):
    # No cold stop declared: report it and let the warm drain run out rather than
    # raising into the host's signal path.
    with caplog.at_level(logging.WARNING, logger="tai42_contract.backend.runtime"):
        assert _BareRuntime().request_terminate() is None
    assert "_BareRuntime declares no cold stop" in caplog.text


def test_backend_abc_is_unchanged_by_the_runtime_module():
    # The runtime surface is purely additive: it adds no abstract member to
    # ``Backend``, whose abstract members stay ``launch`` and ``drain_timeout``.
    assert Backend.__abstractmethods__ == frozenset({"launch", "drain_timeout"})
