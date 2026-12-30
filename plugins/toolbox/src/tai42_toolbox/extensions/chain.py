"""The ``chain`` tool extension (TRANSFORMER kind).

Branches a tool into a ``<tool>_chain`` variant that calls the wrapped tool, transforms its
output with a jq expression, then calls a second named tool with the result. The variant presents
its own composed signature (the wrapped tool's parameters plus ``jq_expression`` and
``next_tool_name``). Needs the ``chain`` extra (jq); fails loudly at import when jq is absent.
"""

import inspect
from typing import Annotated, Any

from fastmcp.server.dependencies import without_injected_parameters
from makefun import create_function
from pydantic import AliasChoices, Field
from pydantic.fields import FieldInfo
from tai42_contract.app import tai42_app
from tai42_contract.extensions import ExtensionKind
from tai42_contract.template import EXPRESSION_ANNOTATION_KEY, TemplatedText, expression_annotation
from tai42_contract.tools import ComposedToolRef
from tai42_kit.utils.data import makefun_func_name

from tai42_toolbox._internal.extensions.base_call import chosen_connection
from tai42_toolbox._internal.extensions.chain_executor import execute_chain
from tai42_toolbox._internal.extensions.signature import with_added_params

# The jq-typed parameter's schema annotation: the composed variant renders the
# templated expression, runs it over the wrapped tool's raw output, and hands the result to
# the second tool as its kwargs object (see ``execute_chain``). Declared on the
# ``Annotated`` parameter type so the derived tool schema carries it; purely
# schema metadata, never validation.
_JQ_EXPRESSION_PARAM = Annotated[
    TemplatedText,
    Field(
        json_schema_extra={
            EXPRESSION_ANNOTATION_KEY: expression_annotation(
                label="expression",
                blurb="the first tool's raw output",
                returns="the second tool's kwargs object",
            )
        }
    ),
]


def _accepted_name(param: inspect.Parameter) -> str:
    """The name a call of the tool gives ``param`` under: its alias where it declares one."""
    default = ... if param.default is param.empty else param.default
    alias = FieldInfo.from_annotated_attribute(param.annotation, default).validation_alias
    if isinstance(alias, AliasChoices):
        alias = alias.choices[0]
    return alias if isinstance(alias, str) else param.name


def _composed_tools(extended_tool: str, kwargs: dict[str, Any]) -> list[ComposedToolRef]:
    """The tools a chained call names: the extended one with its own arguments, then the next one where it is given."""
    arguments = {name: value for name, value in kwargs.items() if name not in ("jq_expression", "next_tool_name")}
    composed = [ComposedToolRef(name=extended_tool, site="the first call", tool_kwargs=arguments)]
    next_tool_name = kwargs.get("next_tool_name")
    if next_tool_name is None:
        return composed
    if not isinstance(next_tool_name, str) or not next_tool_name:
        raise ValueError("next_tool_name must be the name of a tool")
    return [*composed, ComposedToolRef(name=next_tool_name, site="next_tool_name")]


@tai42_app.extensions.extension(kind=ExtensionKind.TRANSFORMER, name="chain", pauses=True, tool_refs=_composed_tools)
def chain(func, orig_name, orig_desc):
    """Branch ``func`` into a chained ``<orig_name>_chain`` variant."""
    # A caller gives no argument the server injects, and the tool's call takes none.
    sig = inspect.signature(without_injected_parameters(func))
    accepted_names = {name: _accepted_name(param) for name, param in sig.parameters.items()}
    defaults = {name: param.default for name, param in sig.parameters.items()}

    # Keyword-only so the required controls can follow any defaulted parameter and arrive in ``kwargs``.
    composed_sig = with_added_params(
        sig.replace(return_annotation=Any),
        inspect.Parameter("jq_expression", inspect.Parameter.KEYWORD_ONLY, annotation=_JQ_EXPRESSION_PARAM),
        inspect.Parameter("next_tool_name", inspect.Parameter.KEYWORD_ONLY, annotation=str),
    )

    async def chained(*args: Any, **kwargs: Any):
        jq_expression = kwargs.pop("jq_expression")
        next_tool_name = kwargs.pop("next_tool_name")
        # A default is the tool's own to apply: handed on, it would be validated as a given value.
        arguments = {
            accepted_names.get(name, name): value
            for name, value in kwargs.items()
            if value is not defaults.get(name, inspect.Parameter.empty)
        }
        return await execute_chain(
            orig_name,
            arguments | await chosen_connection(orig_name, sig.parameters),
            jq_expression=jq_expression,
            next_tool_name=next_tool_name,
        )

    description = f"""Chain extension for '{orig_name}'.
Calls the original tool, applies a jq expression to its output, then calls a second tool with the result.
If the original tool fails, this call ends with that failure and the second tool is not called.
If the original tool pauses, this call answers with that pause; once it is answered, the second tool is not called.

Args:
    jq_expression: jq expression to transform the first tool's output into arguments for the next tool.
    next_tool_name: Name of the tool to call with the transformed output.

Original doc:
{orig_desc}
"""

    return create_function(
        func_signature=composed_sig,
        func_impl=chained,
        # A refused argument is told under this name.
        func_name=makefun_func_name(orig_name),
        module_name=func.__module__,
        doc=description,
    )
