"""The ``batch`` tool extension (TRANSFORMER kind).

Branches a tool into a ``<tool>_batch`` variant that runs many instances of the wrapped tool
from a list of input parameter sets, sequentially or in parallel, returning results in input
order. The variant presents its own composed signature: a ``params`` list typed by a generated
per-tool input model, plus ``execution_mode``, ``max_concurrent``, and ``fail_fast`` controls.
"""

import inspect
from typing import Annotated, Any, Literal

from fastmcp.server.dependencies import without_injected_parameters
from makefun import create_function
from pydantic import ConfigDict, Field, ValidatorFunctionWrapHandler, WrapValidator, create_model
from tai42_contract.app import tai42_app
from tai42_contract.extensions import ExtensionKind
from tai42_contract.tools import ComposedToolRef
from tai42_kit.utils.data import makefun_func_name, snake_to_pascal
from tai42_kit.utils.lc import resolved_type_hints

from tai42_toolbox._internal.extensions.base_call import chosen_connection
from tai42_toolbox._internal.extensions.batch_executor import execute_batch


def _checked_as_given(item: Any, check: ValidatorFunctionWrapHandler) -> Any:
    """``item`` as the caller gave it, once ``check`` passed it: the tool's call reads it by the same schema."""
    check(item)
    return item


def _composed_tools(extended_tool: str, kwargs: dict[str, Any]) -> list[ComposedToolRef]:
    """The tools a batched call names: the extended one, once per item with the item as its arguments."""
    params = kwargs.get("params")
    if params is None:
        return []
    if not isinstance(params, list):
        raise ValueError("params must be a list")  # noqa: TRY004 - a tool_refs reader refuses a malformed call so
    composed: list[ComposedToolRef] = []
    for index, item in enumerate(params):
        if not isinstance(item, dict):
            raise ValueError(f"params[{index}] must be an object")  # noqa: TRY004 - refused as the list around it is
        composed.append(ComposedToolRef(name=extended_tool, site=f"params[{index}]", tool_kwargs=item))
    return composed


@tai42_app.extensions.extension(kind=ExtensionKind.TRANSFORMER, name="batch", pauses=True, tool_refs=_composed_tools)
def batch(func, orig_name, orig_desc):
    """Branch ``func`` into a batched ``<orig_name>_batch`` variant."""
    # A caller gives no argument the server injects, so an item has no field for it.
    presented = without_injected_parameters(func)
    type_hints = resolved_type_hints(presented)
    sig = inspect.signature(presented)

    # Per-tool pydantic input model so each batch item validates against the tool's own schema.
    # The item is as open as the tool: with ``**extra`` every undeclared key is kept, typed as
    # its annotation; without it an undeclared key is refused, as the tool refuses it.
    input_fields: dict[str, Any] = {}
    config = ConfigDict(extra="forbid")
    for key, param in sig.parameters.items():
        field_type = type_hints.get(key, Any)
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            input_fields["__pydantic_extra__"] = (dict[str, field_type], Field(init=False))
            config = ConfigDict(extra="allow")
        elif param.default is not param.empty:
            input_fields[key] = (field_type, param.default)
        else:
            input_fields[key] = (field_type, ...)

    input_name = f"{snake_to_pascal(orig_name)}Input"
    input_class = create_model(input_name, **input_fields, __config__=config, __module__=func.__module__)

    async def batched(*_args: Any, **kwargs: Any):
        params: list[dict[str, Any]] = kwargs["params"]
        connection = await chosen_connection(orig_name, sig.parameters)
        return await execute_batch(
            orig_name,
            [param | connection for param in params],
            execution_mode=kwargs["execution_mode"],
            max_concurrent=kwargs["max_concurrent"],
            fail_fast=kwargs["fail_fast"],
        )

    composed_sig = inspect.Signature(
        parameters=[
            inspect.Parameter(
                "params",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=list[Annotated[input_class, WrapValidator(_checked_as_given)]],
            ),
            inspect.Parameter(
                "execution_mode",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default="sequential",
                annotation=Literal["sequential", "parallel"],
            ),
            inspect.Parameter(
                "max_concurrent", inspect.Parameter.POSITIONAL_OR_KEYWORD, default=None, annotation=int | None
            ),
            inspect.Parameter("fail_fast", inspect.Parameter.POSITIONAL_OR_KEYWORD, default=True, annotation=bool),
        ],
        return_annotation=list[Any],
    )

    description = f"""Batch extension for '{orig_name}'.
Runs multiple instances of the original tool sequentially or in parallel.
If one item pauses, this call answers with that pause; once it is answered, the other items' results are not returned.

Args:
    params: list[{input_name}] — Input parameters for each run.
    execution_mode: 'sequential' or 'parallel'. Defaults to 'sequential'.
    max_concurrent: Limit concurrent tasks in parallel mode.
    fail_fast: Stop on first error if True; otherwise continue, a text saying how it failed in a failed item's place.

Returns:
    List of results in input order.

Original doc:
{orig_desc}
"""

    return create_function(
        func_signature=composed_sig,
        func_impl=batched,
        # A refused argument is told under this name.
        func_name=makefun_func_name(orig_name),
        module_name=func.__module__,
        doc=description,
    )
