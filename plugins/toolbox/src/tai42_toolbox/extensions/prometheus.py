"""The ``prometheus_metrics`` tool extension (WRAPPER kind).

Branches a tool into a ``<tool>_prometheus_metrics`` variant that records a call count, a count
of the calls that raised, and a run-time histogram per invocation. Re-presents the wrapped tool's
signature unchanged, adding no control kwargs. The config's ``labels`` are carried by all three
metrics beside their own. Needs the ``prometheus`` extra; fails loudly at import when it is absent.
"""

import inspect
import time
from typing import Any

from fastmcp.server.dependencies import without_injected_parameters
from makefun import create_function
from tai42_contract.app import tai42_app
from tai42_contract.extensions import ExtensionKind
from tai42_kit.utils.data import makefun_func_name
from tai42_kit.utils.off_loop_call import call_off_loop
from tai42_kit.utils.unset import without_unset

from tai42_toolbox._internal.extensions.metric_labels import LABELS_SCHEMA, label_values
from tai42_toolbox._internal.extensions.prometheus_counters import check_label_names, record_tool_metrics
from tai42_toolbox._internal.extensions.signature import accepted_name

# The declared settings: the optional ``labels``, nothing else.
_CONFIG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"labels": LABELS_SCHEMA},
    "additionalProperties": False,
}


@tai42_app.extensions.extension(kind=ExtensionKind.WRAPPER, name="prometheus_metrics", config_schema=_CONFIG_SCHEMA)
def prometheus_metrics(func, name, description, config=None):
    """Branch ``func`` into a metrics-emitting ``<name>_prometheus_metrics`` variant."""
    labels = (config or {}).get("labels", {})
    check_label_names(labels)
    signature = inspect.signature(func)
    # A label reads the arguments a caller gives, under the names it gives them, and none the server injects.
    given = inspect.signature(without_injected_parameters(func)).parameters
    injected = signature.parameters.keys() - given.keys()
    accepted_names = {key: accepted_name(param) for key, param in given.items()}

    async def wrapper(*args, **kwargs):
        values: dict[str, str] = {}
        if labels:
            arguments = {
                accepted_names.get(key, key): value
                for key, value in without_unset(kwargs).items()
                if key not in injected
            }
            values = await label_values(labels, arguments, name)
        start_time = time.time()
        success = True
        try:
            return await call_off_loop(func, *args, **kwargs)
        except Exception:
            success = False
            raise
        finally:
            duration = time.time() - start_time
            record_tool_metrics(
                title=tai42_app.tools.tool_title(func),
                tool_name=name,
                success=success,
                duration=duration,
                labels=values,
            )

    return create_function(
        func_signature=signature,
        func_impl=wrapper,
        # A refused argument is told under this name.
        func_name=makefun_func_name(name),
        module_name=func.__module__,
        doc=description,
    )
