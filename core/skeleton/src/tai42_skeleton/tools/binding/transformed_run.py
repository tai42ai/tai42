"""The typed runner an extension branch over a preset wraps: the preset's arguments, its run in process."""

from __future__ import annotations

import inspect
from collections import OrderedDict
from collections.abc import Callable
from typing import Annotated, Any, cast

from fastmcp import FastMCP
from fastmcp.tools.function_tool import FunctionTool
from makefun import create_function
from pydantic import Field
from tai42_kit.utils.data import makefun_func_name
from tai42_kit.utils.unset import UNSET, without_unset

from tai42_skeleton.tools.binding.call_connection import (
    CONNECTION_ARGUMENT,
    branch_module,
    presents_the_seams_connection,
)
from tai42_skeleton.tools.binding.in_process_run import in_process_body, preset_return
from tai42_skeleton.tools.binding.preset_tool import PresetTool
from tai42_skeleton.tools.binding.schema import _resolved_signature, schema_signature


def _runner_signature(tool: PresetTool) -> tuple[inspect.Signature, str | None]:
    """The signature ``tool``'s runner presents, and its docstring.

    A preset with an authored input presents its authored schema. Any other takes its parent
    function's own arguments, so it presents that function's resolved signature kept to the names
    its ``parameters`` lists: its hidden arguments and every injected parameter are left to its run,
    and the ``connection`` argument the connector seam added to the seam, which adds it to the branch too.
    Either way an optional argument's default is :data:`~tai42_kit.utils.unset.UNSET`: a default is
    applied by whoever declared it.
    """
    if tool.authored_input:
        return schema_signature(tool.parameters), tool.description
    parent = tool.parent_tool
    if not isinstance(parent, FunctionTool):
        raise TypeError(f"preset {tool.name!r} has no function base to branch")
    properties = dict(tool.parameters.get("properties", {}))
    if presents_the_seams_connection(tool):
        del properties[CONNECTION_ARGUMENT]
    full = _resolved_signature(parent.fn)
    unknown = sorted(set(properties) - set(full.parameters))
    if unknown:
        raise TypeError(
            f"cannot branch-bind {tool.name!r}: argument(s) {', '.join(unknown)} are not parameters of its base"
        )
    kept = [
        param if param.default is inspect.Parameter.empty else _left_to_its_function(param, properties[param.name])
        for param in full.parameters.values()
        if param.name in properties
    ]
    return full.replace(parameters=kept, return_annotation=inspect.Signature.empty), parent.fn.__doc__


def _left_to_its_function(param: inspect.Parameter, advertised: dict[str, Any]) -> inspect.Parameter:
    """``param`` defaulting to the omitted-value marker, the default ``advertised`` states kept on its schema."""
    if "default" not in advertised:
        return param.replace(default=UNSET)
    annotation = Any if param.annotation is inspect.Parameter.empty else param.annotation
    described = Annotated[annotation, Field(json_schema_extra={"default": advertised["default"]})]
    return param.replace(default=UNSET, annotation=described)


def _transformed_tool_runner(tool: PresetTool, fastmcp: Callable[[], FastMCP]) -> Callable[..., Any]:
    """An async function presenting ``tool``'s arguments whose body runs ``tool`` in process.

    The supplied arguments, bound through the presented signature, are the call's, less every
    omitted-value marker; it returns the preset's return (:func:`preset_return`).
    """
    signature, doc = _runner_signature(tool)

    async def run(*args: Any, **kwargs: Any) -> Any:
        bound = signature.bind(*args, **kwargs)
        returned = await in_process_body(tool.name, tool, fastmcp())(without_unset(bound.arguments))
        return await preset_return(tool, returned)

    # makefun's ``doc`` is annotated ``str`` but accepts ``None`` (its own default).
    return create_function(
        signature,
        cast(Callable[[Any], Any], run),
        func_name=makefun_func_name(tool.name),
        module_name=branch_module(tool),
        doc=cast(str, doc),
    )


# One runner per tool object, so a repeated resolve yields the SAME callable and fastmcp's
# identity-keyed caches still hit. Keyed on ``id`` (a fastmcp ``Tool`` is unhashable): safe only
# because the runner strongly references its tool, pinning that id for the entry's life. Dropped
# when the serving generation advances, so it holds only the live epoch's tools.
_RUNNER_CACHE_MAX = 2048
_runner_cache: OrderedDict[int, Callable[..., Any]] = OrderedDict()
_runner_cache_epoch: int | None = None


def transformed_tool_runner(tool: PresetTool, fastmcp: Callable[[], FastMCP]) -> Callable[..., Any]:
    """The cached :func:`_transformed_tool_runner` of ``tool``; ``fastmcp`` yields the live server at call time."""
    from tai42_skeleton.app.epoch import current_epoch_or_none

    global _runner_cache_epoch
    epoch = current_epoch_or_none()
    number = epoch.number if epoch is not None else None
    if number != _runner_cache_epoch:
        _runner_cache.clear()
        _runner_cache_epoch = number
    key = id(tool)
    cached = _runner_cache.get(key)
    if cached is not None:
        _runner_cache.move_to_end(key)
        return cached
    runner = _transformed_tool_runner(tool, fastmcp)
    _runner_cache[key] = runner
    if len(_runner_cache) > _RUNNER_CACHE_MAX:
        _runner_cache.popitem(last=False)
    return runner
