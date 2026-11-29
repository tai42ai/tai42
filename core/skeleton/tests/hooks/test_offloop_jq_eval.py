"""The hooks firing path evaluates its authored jq off the event loop, in a compute worker. The
condition routes through the shared ``run_jq_first`` helper; the door-contract ``start_expr``
routes through the door-contract evaluator, which evaluates through the same seam. A fire-time
jq error still propagates loudly — no site swallows it."""

from __future__ import annotations

import logging

from tai42_contract.hooks import HookParams
from tai42_contract.template import TemplatedText

import tai42_skeleton.hooks.managers.base_hooks_manager as bhm
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings


async def test_condition_and_expr_evaluate_through_the_compute_worker_helper(hook_runs, make_app, monkeypatch):
    calls: list[tuple[str, dict]] = []
    real = bhm.run_jq_first

    async def _spy(expression, payload):
        calls.append((expression, payload))
        return await real(expression, payload)

    monkeypatch.setattr(bhm, "run_jq_first", _spy)

    app = make_app()
    manager = InMemoryHooksManager(HooksSettings())
    hook_runs.use(manager)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="c",
            topic="t",
            tool="noop",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            condition=TemplatedText(content='.status == "ready"'),
            start_expr=TemplatedText(content="{id: .id}"),
        )
    )

    await manager.on_event("t", {"id": 3, "status": "ready"})
    await hook_runs.drain()

    # The condition runs through the compute-worker ``run_jq_first`` helper; the ``start_expr`` runs
    # through the door-contract evaluator, and its transformed result reaching the tool proves it.
    assert app.tools.runs == [("noop", {"id": 3})]
    assert ('.status == "ready"', {"id": 3, "status": "ready"}) in calls


async def test_fire_time_jq_error_is_not_swallowed(hook_runs, make_app, caplog):
    app = make_app()
    manager = InMemoryHooksManager(HooksSettings())
    hook_runs.use(manager)
    await manager.register(
        # Compiles at register time, raises at evaluation (string -> number).
        HookParams(
            owner="k-fire",
            name="bad",
            topic="t",
            tool="noop",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            condition=TemplatedText(content=".x | tonumber"),
        )
    )

    with caplog.at_level(logging.ERROR):
        await manager.on_event("t", {"x": "abc"})
        await hook_runs.drain()

    # The condition's evaluation error is the hook's own failure: surfaced loudly in the
    # log (never swallowed as a cleanly-false skip) and the hook does not fire.
    assert app.tools.runs == []
    assert any(rec.levelno == logging.ERROR and "bad" in rec.getMessage() for rec in caplog.records)
