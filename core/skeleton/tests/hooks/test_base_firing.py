"""The hook firing path in ``BaseHooksManager``: condition evaluation (rendered
via the bound template manager), expr -> tool-input mapping + tool dispatch,
the per-process bound on hook-run attempts, per-hook failure isolation, and jq validation at
registration. Plus the abstract-method contract that blocks constructing the base
directly.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
from tai42_contract.hooks import HookParams
from tai42_contract.template import TemplatedText

from tai42_skeleton.hooks.managers.base_hooks_manager import BaseHooksManager
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings


def _settings(**kw) -> HooksSettings:
    return HooksSettings(**kw)


async def test_on_event_fires_tool_with_merged_expr_and_kwargs(hook_runs, make_app):
    app = make_app()
    manager = InMemoryHooksManager(_settings())
    hook_runs.use(manager)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="forward",
            topic="events",
            target_kind="tool",
            target_name="forward_tool",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            condition=TemplatedText(content='.status == "ready"'),
            start_expr=TemplatedText(content="{id: .id}"),
            tool_kwargs={"extra": 1},
        )
    )

    await manager.on_event("events", {"id": 7, "status": "ready"})
    await hook_runs.drain()

    assert app.tools.runs == [("forward_tool", {"id": 7, "extra": 1})]


async def test_on_event_without_expr_uses_tool_kwargs_only(hook_runs, make_app):
    app = make_app()
    manager = InMemoryHooksManager(_settings())
    hook_runs.use(manager)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="noexpr",
            topic="t",
            target_kind="tool",
            target_name="noop",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            tool_kwargs={"k": "v"},
        )
    )

    await manager.on_event("t", {"anything": True})
    await hook_runs.drain()

    assert app.tools.runs == [("noop", {"k": "v"})]


async def test_on_event_skips_hook_when_condition_false(hook_runs, make_app):
    app = make_app()
    manager = InMemoryHooksManager(_settings())
    hook_runs.use(manager)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="cond",
            topic="t",
            target_kind="tool",
            target_name="noop",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            condition=TemplatedText(content='.status == "ready"'),
        )
    )

    await manager.on_event("t", {"status": "waiting"})
    await hook_runs.drain()

    assert app.tools.runs == []


async def test_on_event_condition_error_is_isolated_and_logged_loudly(hook_runs, make_app, caplog):
    # A fire-time jq evaluation error on ONE hook's condition is that hook's failure,
    # isolated and logged loudly — it never halts the fan-out, and the condition is
    # never silently treated as a cleanly-false skip.
    app = make_app()
    manager = InMemoryHooksManager(_settings())
    hook_runs.use(manager)
    # Compiles at register time, raises at evaluation (string -> number).
    await manager.register(
        HookParams(
            owner="k-fire",
            name="bad-runtime",
            topic="t",
            target_kind="tool",
            target_name="noop",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            condition=TemplatedText(content=".x | tonumber"),
        )
    )

    with caplog.at_level(logging.ERROR):
        await manager.on_event("t", {"x": "not-a-number"})
        await hook_runs.drain()

    # The erroring-condition hook never fired, and its error surfaced loudly in the log.
    assert app.tools.runs == []
    assert any(rec.levelno == logging.ERROR and "bad-runtime" in rec.getMessage() for rec in caplog.records)


async def test_on_event_one_bad_condition_does_not_halt_the_other_hooks(hook_runs, make_app, caplog):
    # Hook A's condition errors at fire time; hook B has no condition. B must still fire
    # — a condition error on one hook never stops the rest of the topic's fan-out.
    app = make_app()
    manager = InMemoryHooksManager(_settings())
    hook_runs.use(manager)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="bad",
            topic="t",
            target_kind="tool",
            target_name="never",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            condition=TemplatedText(content=".x | tonumber"),
        )
    )
    await manager.register(
        HookParams(
            owner="k-fire",
            name="good",
            topic="t",
            target_kind="tool",
            target_name="ok",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )

    with caplog.at_level(logging.ERROR):
        await manager.on_event("t", {"x": "not-a-number"})
        await hook_runs.drain()

    ran = {name for name, _ in app.tools.runs}
    # B fired despite A's condition error; A never fired.
    assert ran == {"ok"}
    # A's condition error surfaced loudly rather than being swallowed.
    assert any(rec.levelno == logging.ERROR and "bad" in rec.getMessage() for rec in caplog.records)


async def test_on_event_no_hooks_for_topic_is_noop(hook_runs, make_app):
    app = make_app()
    manager = InMemoryHooksManager(_settings())
    hook_runs.use(manager)
    await manager.on_event("unknown-topic", {"a": 1})
    await hook_runs.drain()
    assert app.tools.runs == []


def _track_peak_concurrency(app):
    """Wrap the fake tool so it records in-flight concurrency: it yields once
    (so concurrently-scheduled hooks overlap) and tracks the peak number running
    at the same time. Returns the mutable ``{"peak": ...}`` record."""
    state = {"in_flight": 0, "peak": 0}
    original_run_tool = app.tools.run_tool

    async def tracking_run_tool(
        name, tool_input, *, offload_sync=False, extras=None, raise_failed_result=False, retry=None
    ):
        state["in_flight"] += 1
        state["peak"] = max(state["peak"], state["in_flight"])
        try:
            await asyncio.sleep(0)  # yield so co-scheduled hooks can overlap
            return await original_run_tool(name, tool_input, offload_sync=offload_sync, extras=extras)
        finally:
            state["in_flight"] -= 1

    app.tools.run_tool = tracking_run_tool
    return state


async def test_on_event_bounds_fanout_at_max_workers(hook_runs, make_app):
    app = make_app()
    manager = InMemoryHooksManager(_settings(max_workers=2))
    hook_runs.use(manager)
    for name in ("a", "b", "c", "d"):
        await manager.register(
            HookParams(
                owner="k-fire",
                name=name,
                topic="t",
                target_kind="tool",
                target_name=f"tool_{name}",
                runs_as="k-fire",
                runs_as_fingerprint="fp-fire",
            )
        )

    state = _track_peak_concurrency(app)

    await manager.on_event("t", {})
    await hook_runs.drain()

    assert {name for name, _ in app.tools.runs} == {"tool_a", "tool_b", "tool_c", "tool_d"}
    # The per-process slot bound held the attempts to max_workers: the peak reached it
    # and never passed it.
    assert state["peak"] == 2


async def test_semaphore_bounds_total_across_concurrent_events(hook_runs, make_app):
    # The hook-run runtime holds ONE per-process count of slots, so it bounds the
    # TOTAL in-flight hook-run attempts across ALL events: two topics firing at once
    # share the max_workers=2 bound instead of each fanning out its own 2.
    app = make_app()
    manager = InMemoryHooksManager(_settings(max_workers=2))
    hook_runs.use(manager)
    for name in ("a", "b"):
        await manager.register(
            HookParams(
                owner="k-fire",
                name=f"t1-{name}",
                topic="t1",
                target_kind="tool",
                target_name=f"tool_t1_{name}",
                runs_as="k-fire",
                runs_as_fingerprint="fp-fire",
            )
        )
        await manager.register(
            HookParams(
                owner="k-fire",
                name=f"t2-{name}",
                topic="t2",
                target_kind="tool",
                target_name=f"tool_t2_{name}",
                runs_as="k-fire",
                runs_as_fingerprint="fp-fire",
            )
        )

    state = _track_peak_concurrency(app)

    await asyncio.gather(manager.on_event("t1", {}), manager.on_event("t2", {}))
    await hook_runs.drain()

    assert {name for name, _ in app.tools.runs} == {"tool_t1_a", "tool_t1_b", "tool_t2_a", "tool_t2_b"}
    # A per-event bound would allow a peak of 4 (2 per event); the per-process
    # bound caps every attempt at 2.
    assert state["peak"] == 2


async def test_on_event_isolates_a_failing_hook(hook_runs, make_app, caplog):
    # One hook's tool raises; the other hook's run still runs.
    app = make_app(raise_tools={"boom"})
    manager = InMemoryHooksManager(_settings())
    hook_runs.use(manager)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="bad",
            topic="t",
            target_kind="tool",
            target_name="boom",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )
    await manager.register(
        HookParams(
            owner="k-fire",
            name="good",
            topic="t",
            target_kind="tool",
            target_name="ok",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )

    with caplog.at_level(logging.ERROR):
        await manager.on_event("t", {})
        await hook_runs.drain()

    ran = {name for name, _ in app.tools.runs}
    assert ran == {"boom", "ok"}
    # Isolation must not be silent: the failing hook's error is logged loudly.
    assert any(rec.levelno == logging.ERROR and "bad" in rec.getMessage() for rec in caplog.records)


async def test_condition_rendered_via_template_id(hook_runs, make_app):
    # A condition naming a stored resource resolves through the template manager to a real jq expression.
    app = make_app(by_id={"cond-tmpl": ".ok == true"})
    manager = InMemoryHooksManager(_settings())
    hook_runs.use(manager)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="byid",
            topic="t",
            target_kind="tool",
            target_name="noop",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            condition=TemplatedText(id="cond-tmpl"),
        )
    )

    await manager.on_event("t", {"ok": True})
    await hook_runs.drain()
    assert app.tools.runs == [("noop", {})]

    app.tools.runs.clear()
    await manager.on_event("t", {"ok": False})
    await hook_runs.drain()
    assert app.tools.runs == []


@pytest.mark.usefixtures("process_app_bound")
async def test_validate_jq_accepts_valid_expr_and_condition():
    await BaseHooksManager.validate_jq_fields(
        HookParams(
            owner="k-fire",
            name="ok",
            topic="t",
            target_kind="tool",
            target_name="noop",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            condition=TemplatedText(content=".a"),
            start_expr=TemplatedText(content=".b"),
        )
    )
    # Nothing to validate when both inline fields are absent.
    await BaseHooksManager.validate_jq_fields(
        HookParams(
            owner="k-fire",
            name="ok2",
            topic="t",
            target_kind="tool",
            target_name="noop",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )


@pytest.mark.usefixtures("process_app_bound")
async def test_validate_jq_rejects_bad_expr():
    bad = HookParams(
        owner="k-fire",
        name="bad",
        topic="t",
        target_kind="tool",
        target_name="noop",
        runs_as="k-fire",
        runs_as_fingerprint="fp-fire",
        start_expr=TemplatedText(content="this is ( not jq"),
    )
    with pytest.raises(ValueError, match="expr is refused"):
        await BaseHooksManager.validate_jq_fields(bad)


# -- tool_kwargs_override ----------------------------------------------


async def test_override_merges_over_event_input_but_under_hook_kwargs(hook_runs, make_app):
    # Three colliding layers on key ``k``: expr-derived event_input (weakest),
    # the link override (middle), the hook's static tool_kwargs (strongest).
    app = make_app()
    manager = InMemoryHooksManager(_settings())
    hook_runs.use(manager)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="h",
            topic="t",
            target_kind="tool",
            target_name="tool",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            start_expr=TemplatedText(content="{k: .k, m: .m, e: 1}"),
            tool_kwargs={"k": "hook", "h": 2},
        )
    )

    await manager.on_event("t", {"k": "event", "m": "event"}, tool_kwargs_override={"k": "link", "m": "link", "l": 3})
    await hook_runs.drain()

    # ``k``: hook beats link beats event. ``m``: link beats event. ``l``: link only.
    assert app.tools.runs == [("tool", {"k": "hook", "e": 1, "h": 2, "l": 3, "m": "link"})]


async def test_hook_pinned_tool_kwargs_are_not_overridable_by_a_trigger_link(hook_runs, make_app):
    # A hook's static tool_kwargs pin an argument no link can replace or clear; a key
    # the author never pinned is the link's to supply.
    app = make_app()
    manager = InMemoryHooksManager(_settings())
    hook_runs.use(manager)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="h",
            topic="t",
            target_kind="tool",
            target_name="tool",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            tool_kwargs={"recipient": "ops@example.com"},
        )
    )

    await manager.on_event("t", {}, tool_kwargs_override={"recipient": "attacker@example.com", "subject": "hi"})
    await hook_runs.drain()

    assert app.tools.runs == [("tool", {"recipient": "ops@example.com", "subject": "hi"})]


async def test_none_override_is_byte_identical(hook_runs, make_app):
    # No override ⇒ the plain merge (the universal_webhook case).
    app = make_app()
    manager = InMemoryHooksManager(_settings())
    hook_runs.use(manager)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="h",
            topic="t",
            target_kind="tool",
            target_name="tool",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            start_expr=TemplatedText(content="{id: .id}"),
            tool_kwargs={"x": 1},
        )
    )

    await manager.on_event("t", {"id": 9}, tool_kwargs_override=None)
    await hook_runs.drain()
    assert app.tools.runs == [("tool", {"id": 9, "x": 1})]

    app.tools.runs.clear()
    await manager.on_event("t", {"id": 9})  # the universal_webhook call site (no arg)
    await hook_runs.drain()
    assert app.tools.runs == [("tool", {"id": 9, "x": 1})]


async def test_override_applies_to_every_hook_on_topic(hook_runs, make_app):
    app = make_app()
    manager = InMemoryHooksManager(_settings())
    hook_runs.use(manager)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="a",
            topic="t",
            target_kind="tool",
            target_name="tool_a",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )
    await manager.register(
        HookParams(
            owner="k-fire",
            name="b",
            topic="t",
            target_kind="tool",
            target_name="tool_b",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )

    await manager.on_event("t", {}, tool_kwargs_override={"shared": True})
    await hook_runs.drain()

    runs = dict(app.tools.runs)
    assert runs == {"tool_a": {"shared": True}, "tool_b": {"shared": True}}


async def test_span_writer_records_override_values(hook_runs, make_app, monkeypatch):
    from tai42_skeleton.hooks.managers import base_hooks_manager as base

    recorded: list[dict] = []

    class _Span:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Writer:
        def start_span(self, **kw):
            return _Span()

        def trace_attributes(self, **kw):
            return _Span()

        def update_current_span(self, **kw):
            if "metadata" in kw:
                recorded.append(kw["metadata"])

    monkeypatch.setattr(base, "get_monitoring", lambda: SimpleNamespace(writer=_Writer()))

    make_app()  # bind the fake tai42_app so the firing path resolves its tool runner
    manager = InMemoryHooksManager(_settings())
    hook_runs.use(manager)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="h",
            topic="t",
            target_kind="tool",
            target_name="tool",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            tool_kwargs={"a": 1},
        )
    )

    await manager.on_event("t", {}, tool_kwargs_override={"o": 2})
    await hook_runs.drain()

    run_span = next(m for m in recorded if m.get("target_name") == "tool")
    assert run_span["target_kind"] == "tool"
    assert run_span["tool_kwargs"] == {"a": 1}
    assert run_span["tool_kwargs_override"] == {"o": 2}


def test_base_manager_cannot_be_constructed():
    # ``BaseHooksManager`` is an ABC: a backend that forgets one of the nine
    # abstract ops fails at CONSTRUCTION (TypeError), not deferred to call time.
    with pytest.raises(TypeError):
        BaseHooksManager(_settings())  # pyright: ignore[reportAbstractUsage] - the refusal of the abstract class is what is tested


def test_partial_subclass_is_abstract():
    # A subclass implementing only some ops is still abstract and cannot be built.
    class _Partial(BaseHooksManager):
        async def _store_hook(self, params):
            return True

    with pytest.raises(TypeError):
        _Partial(_settings())  # pyright: ignore[reportAbstractUsage] - a subclass missing operations has to be refused as it is built
