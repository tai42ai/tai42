"""The per-invoke run binding: a run's config carrying the callbacks that record its model calls.

Every chat-model call carries its recording through :func:`bind_run_trace`, bound by the call that
starts the run or inherited from the run it is part of: its usage reported to the dispatch it runs in,
and the active monitoring backend recording it under the run's lineage, no matter which agent drove
it. The lineage itself comes from the run-trace opener in
:mod:`tai42_kit.monitoring.run_trace`.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from langchain_core.callbacks import BaseCallbackManager
from langchain_core.runnables import ensure_config
from tai42_contract.app import tai42_app
from tai42_contract.monitoring import TraceContext

from tai42_kit.llm.model_call_usage import DispatchUsageCallbackHandler
from tai42_kit.llm.monitoring_callbacks import ChainPayloads, MonitoringCallbackHandler
from tai42_kit.llm.recorded_calls import RecordedToolCalls

# One reporter for every run: a run inside another inherits the outer run's callbacks, and LangChain adds one
# handler once, so a request reports its usage once at any depth.
_USAGE_REPORTER = DispatchUsageCallbackHandler()


def _handlers_of_the_run_around() -> list[MonitoringCallbackHandler]:
    """The handlers recording the run this is called in; none outside one."""
    around = ensure_config().get("callbacks")
    if not isinstance(around, BaseCallbackManager):
        return []
    return [handler for handler in around.handlers if isinstance(handler, MonitoringCallbackHandler)]


def bind_run_trace(
    config: dict[str, Any] | None,
    context: TraceContext | None,
    *,
    grouping_nodes: frozenset[str] = frozenset(),
    chain_payloads: ChainPayloads = "references",
    tool_calls: RecordedToolCalls | None = None,
) -> dict[str, Any]:
    """``config`` copied by value, with the recording callbacks appended after the caller's own.

    The copy is a fresh top-level mapping, a fresh ``configurable`` and a fresh ``callbacks`` list, so one base
    config can feed many parallel invocations without colliding. The usage reporter is appended unless the config
    holds it already; a :class:`MonitoringCallbackHandler` bound to ``context`` after it, only when ``context`` is
    not ``None`` and the active writer records (``is_recording()``).

    ``grouping_nodes`` names the framework nodes that hold steps rather than being one.
    ``chain_payloads='references'`` (default) — each chain run records a manifest that
    references the record where each value first appeared, by identity; ``'producer'`` —
    the producer records chain-run inputs/outputs itself. A run declared through
    ``declared_chain_payload`` records the producer's ``build`` result in either mode, as does a
    model run directly under it. Every other model run and each tool run is recorded in full either
    way, ``tool_calls`` giving the form a call of the run's tools is recorded in.

    A run bound inside another recorded run, in a tool of it, is recorded by its own handler alone, under
    ``context``: its config names its run id, which the outer run's handler leaves out, so it serves one run at a time.
    """
    source: dict[str, Any] = dict(config or {})
    callbacks: list[Any] = list(source.get("callbacks", []))
    if _USAGE_REPORTER not in callbacks:
        callbacks.append(_USAGE_REPORTER)
    bound: dict[str, Any] = dict(source)
    if context is not None:
        writer = tai42_app.monitoring.active.writer
        if writer.is_recording():
            for handler in _handlers_of_the_run_around():
                handler.leave_run(bound.setdefault("run_id", uuid4()))
            callbacks.append(
                MonitoringCallbackHandler(
                    writer,
                    context,
                    grouping_nodes=grouping_nodes,
                    chain_payloads=chain_payloads,
                    tool_calls=tool_calls,
                )
            )
    bound["configurable"] = dict(source.get("configurable", {}))
    bound["callbacks"] = callbacks
    return bound
