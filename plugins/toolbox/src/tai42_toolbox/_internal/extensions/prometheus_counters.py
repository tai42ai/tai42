"""Metric settings and counters for the ``prometheus_metrics`` tool extension.

Holds the namespace/runtime settings, the process-wide counters and histogram, and
:func:`record_tool_metrics` that the extension calls per invocation.

Needs the ``prometheus`` extra (``prometheus-client``); the module fails loudly at
import with an install hint when it is absent, never a silent skip.
"""

from typing import Any, cast

from pydantic import Field
from tai42_kit.settings import TaiBaseSettings, settings_cache

try:
    from prometheus_client import REGISTRY, Counter, Histogram
    from prometheus_client.metrics import MetricWrapperBase
except ImportError as exc:
    raise ImportError(
        "The 'prometheus_metrics' tool extension needs the prometheus-client library. "
        "Install it with: pip install 'tai42-toolbox[prometheus]'"
    ) from exc


class PrometheusSettings(TaiBaseSettings):
    """Namespace and runtime label applied to the emitted metrics."""

    prometheus_metrics_namespace: str = Field(
        default="tai", description="Prefix of the tool metric names, as in <namespace>_tool_call_count."
    )
    prometheus_runtime: str = Field(
        default="main",
        description="Value of the runtime label on every tool metric, telling apart the processes that report.",
    )


@settings_cache
def prometheus_settings() -> PrometheusSettings:
    return PrometheusSettings()


def _process_metric[M: MetricWrapperBase](kind: type[M], name: str, documentation: str, **options: Any) -> M:
    """The process's one metric ``name`` in the tool metrics' namespace, registered on first use.

    The registry outlives this module, which a running server may import again, and refuses a second registration of a
    name; so the metric is read from it.
    """
    full_name = f"{prometheus_settings().prometheus_metrics_namespace}_{name}"
    registered = REGISTRY._names_to_collectors.get(full_name)
    if registered is None:
        return kind(full_name, documentation, ["title", "name", "runtime"], **options)
    return cast(M, registered)


def tool_call_count() -> Counter:
    return _process_metric(Counter, "tool_call_count", "Total number of tool calls")


def tool_error_count() -> Counter:
    return _process_metric(
        Counter,
        "tool_error_count",
        "Total number of tool calls that raised; a failure handed back as an error result is not counted",
    )


def tool_run_time() -> Histogram:
    return _process_metric(
        Histogram, "tool_run_time_seconds", "Duration of tool calls in seconds", buckets=[0.1, 0.5, 1, 2, 5, 10]
    )


def record_tool_metrics(title: str, tool_name: str, success: bool, duration: float) -> None:
    labels = {"title": title, "name": tool_name, "runtime": prometheus_settings().prometheus_runtime}
    tool_call_count().labels(**labels).inc()
    if not success:
        tool_error_count().labels(**labels).inc()
    tool_run_time().labels(**labels).observe(duration)
