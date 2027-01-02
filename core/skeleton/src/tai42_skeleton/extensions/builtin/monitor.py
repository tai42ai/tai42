"""The ``monitor`` builtin tool extension.

A tool extension extends a single tool (plugins extend the platform). ``monitor``
is a WRAPPER-kind tool extension: opt in per tool via the manifest
``extensions`` map (``extensions: {toolname: [monitor]}``) and every standalone
call of the branch tool is traced as one live ``SpanKind.TOOL`` span.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from makefun import create_function
from tai42_contract.app import tai42_app
from tai42_contract.extensions import ExtensionKind
from tai42_contract.monitoring import MonitoringLevel, SpanKind
from tai42_kit.utils.data import makefun_func_name
from tai42_kit.utils.data.json_schema_util.argument_schema import ArgumentSchema
from tai42_kit.utils.data.recorded_arguments import recorded_arguments
from tai42_kit.utils.error_text import error_text
from tai42_kit.utils.off_loop_call import call_off_loop
from tai42_kit.utils.unset import without_unset

from tai42_skeleton.monitoring import get_monitoring
from tai42_skeleton.tools.binding.schema import _derive_input_schema


@tai42_app.extensions.extension(kind=ExtensionKind.WRAPPER, name="monitor")
def monitor(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Trace a standalone tool call as one live ``SpanKind.TOOL`` span.

    ``monitor`` takes no author config: it is a config-agnostic three-argument
    factory, so the apply site calls it without a config argument and rejects any
    config bound to it.

    A WRAPPER tool extension: it presents the wrapped tool's input signature
    unchanged (re-presented with ``makefun`` so the branch is schema-identical to
    the original). The span carries the wrapped tool's name and times
    the call live, so it carries real wall-clock latency. When a trace is already
    active the call belongs to it, so this suppresses itself and just runs the tool:
    with the skeleton's database configured, every outermost dispatch holds its
    ``run`` span current, so the extension emits only for a call made with no
    database configured and no trace active.
    Errors propagate in both the emitting and the suppressed path; on error the
    span is marked ``MonitoringLevel.ERROR`` before the exception is re-raised.

    The span input is the caller-supplied arguments: an optional argument the caller
    left out (the omitted-value marker of a synthesized signature) is absent from it, and
    one the tool's input schema marks a secret is wrapped.
    The wrapped tool still receives the arguments as they came.
    """
    schema = ArgumentSchema(_derive_input_schema(func))

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        writer = get_monitoring().writer
        if writer.current_trace_id() is not None:
            return await call_off_loop(func, *args, **kwargs)

        # The input is the caller-supplied arguments; the writer masks any wrapped
        # secret in them or in the result.
        with writer.start_span(
            name=name,
            kind=SpanKind.TOOL,
            input_={"args": args, "kwargs": recorded_arguments(without_unset(kwargs), schema)},
        ) as span:
            try:
                result = await call_off_loop(func, *args, **kwargs)
            except Exception as e:
                span.update(level=MonitoringLevel.ERROR, status_message=error_text(e))
                raise
            span.update(output=result)
            return result

    return create_function(
        func_signature=inspect.signature(func),
        func_impl=wrapper,
        # A refused argument is told under this name.
        func_name=makefun_func_name(name),
        module_name=func.__module__,
        doc=description,
    )
