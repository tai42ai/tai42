"""Metric settings and counters for the ``prometheus_metrics`` tool extension.

Holds the namespace/runtime settings, the process-wide counters and histogram, and
:func:`record_tool_metrics` that the extension calls per invocation.

Needs the ``prometheus`` extra (``prometheus-client``); the module fails loudly at
import with an install hint when it is absent, never a silent skip.
"""

import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any, cast

from pydantic import Field
from tai42_kit.settings import TaiBaseSettings, settings_cache

try:
    from prometheus_client import REGISTRY, Counter, Histogram
    from prometheus_client.metrics import MetricWrapperBase
    from prometheus_client.metrics_core import Metric
    from prometheus_client.registry import Collector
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


# The labels every tool metric carries.
_OWN_LABELS = ("title", "name", "runtime")

# A label name as the text format of a scrape writes it.
_LABEL_NAME = re.compile("[a-zA-Z_][a-zA-Z0-9_]*")


def check_label_names(names: Iterable[str]) -> None:
    """Refuse, naming it, a label name the tool metrics cannot carry beside their own (``ValueError``)."""
    for name in names:
        if name in _OWN_LABELS:
            raise ValueError(f"the metric label {name!r} is one every tool metric already carries")
        # Prometheus keeps the names that open with two underscores, and ``le`` for a histogram's buckets.
        if not _LABEL_NAME.fullmatch(name) or name.startswith("__") or name == "le":
            raise ValueError(f"{name!r} is not a label name Prometheus takes")


class _ToolMetric[M: MetricWrapperBase](Collector):
    """One metric name whose series carry different sets of labels, told apart by the labels' names.

    A metric of the library has one set of label names, and its registry takes one collector per metric name. So this
    is the name's collector: it holds one library metric for each set, made outside the registry, and gives a scrape
    the series of all as one metric.
    """

    def __init__(self, new_metric: Callable[[tuple[str, ...]], M], names: tuple[str, ...]) -> None:
        self._new_metric = new_metric
        self._by_label_names: dict[tuple[str, ...], M] = {names: new_metric(names)}

    def labels(self, **labels: str) -> M:
        names = tuple(sorted(labels))
        metric = self._by_label_names.get(names)
        if metric is None:
            metric = self._by_label_names.setdefault(names, self._new_metric(names))
        return metric.labels(**labels)

    def describe(self) -> Iterable[Metric]:
        return next(iter(self._by_label_names.values())).describe()

    def collect(self) -> Iterable[Metric]:
        first, *others = [found for metric in tuple(self._by_label_names.values()) for found in metric.collect()]
        for other in others:
            first.samples.extend(other.samples)
        return [first]


def _series[M: MetricWrapperBase](
    kind: type[M], name: str, documentation: str, labels: Mapping[str, str], **options: Any
) -> M:
    """The series of ``labels`` in the process's one metric ``name`` of the tool metrics' namespace.

    The metric's collector is registered on first use. The registry outlives this module, which a running server may
    import again, and refuses a second registration of a name; so the collector is read from it.
    """
    full_name = f"{prometheus_settings().prometheus_metrics_namespace}_{name}"
    registered = REGISTRY._names_to_collectors.get(full_name)
    if registered is None:
        metric = _ToolMetric(
            lambda names: kind(full_name, documentation, names, registry=None, **options), tuple(sorted(labels))
        )
        try:
            REGISTRY.register(metric)
        except ValueError:
            # The name was registered since the lookup: by another thread's first use, or by an import of this module
            # before this one.
            registered = REGISTRY._names_to_collectors[full_name]
        else:
            registered = metric
    return cast(_ToolMetric[M], registered).labels(**labels)


def _tool_call_count(labels: Mapping[str, str]) -> Counter:
    return _series(Counter, "tool_call_count", "Total number of tool calls", labels)


def _tool_error_count(labels: Mapping[str, str]) -> Counter:
    return _series(
        Counter,
        "tool_error_count",
        "Total number of tool calls that raised; a failure handed back as an error result is not counted",
        labels,
    )


def _tool_run_time(labels: Mapping[str, str]) -> Histogram:
    return _series(
        Histogram,
        "tool_run_time_seconds",
        "Duration of tool calls in seconds",
        labels,
        buckets=[0.1, 0.5, 1, 2, 5, 10],
    )


def record_tool_metrics(
    title: str, tool_name: str, success: bool, duration: float, labels: Mapping[str, str] | None = None
) -> None:
    """Record one call of ``tool_name``; every metric carries ``labels`` beside the tool metrics' own."""
    own = {"title": title, "name": tool_name, "runtime": prometheus_settings().prometheus_runtime}
    carried = {**(labels or {}), **own}
    _tool_call_count(carried).inc()
    if not success:
        _tool_error_count(carried).inc()
    _tool_run_time(carried).observe(duration)
