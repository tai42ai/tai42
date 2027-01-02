"""Chain execution for the ``chain`` tool extension.

Calls a tool, transforms its output with a jq expression, then calls a second
named tool with the transformed result. The composed signature the extension
presents lives with its factory; this module holds only the runner.

Needs the ``chain`` extra (jq, via ``tai42-kit[jq]``); the module fails loudly at
import with an install hint when jq is absent, never a silent skip.
"""

import importlib
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.template import TemplatedText
from tai42_kit.presets import given_text_owner
from tai42_kit.utils.data import failed_result
from tai42_kit.utils.data.jq_library_provider import bound_view
from tai42_kit.utils.data.jq_util import run_jq_first
from tai42_kit.utils.render import render_templated_text

try:
    importlib.import_module("jq")
except ImportError as exc:
    raise ImportError(
        "The 'chain' tool extension needs the jq library. Install it with: pip install 'tai42-toolbox[chain]'"
    ) from exc


async def execute_chain(
    tool_name: str,
    tool_arguments: dict[str, Any],
    jq_expression: TemplatedText,
    next_tool_name: str,
) -> Any:
    """Call ``tool_name``, transform its output with ``jq_expression``, then call ``next_tool_name``.

    The second call takes the transformed result. The expression composes in the view of the jq
    library of whose text it is: the owner of the preset that fixes it, else the caller.

    If the first stage async-parks it returns the ``SuspendedInteraction`` park SIGNAL; the
    chain PROPAGATES it verbatim instead of feeding the sentinel to jq (which would fail to
    read it as data) or handing it to the next stage. The chain parks as a whole; the caller's
    park recognition fires on the surfaced signal, and the answer that resumes the first stage
    runs no second one. A park of the second stage propagates by being the return value.

    If the first stage fails, the chain ends with that failure: what it raised is raised, and an
    error result is returned as the error result it is. A failure of the second stage is the
    chain's own in the same way.
    """
    first_result = await tai42_app.tools.run_tool(tool_name, tool_arguments, offload_sync=True)
    # A parked first stage surfaces the sentinel; propagate it rather than feeding a park
    # signal into jq or the next tool. The chain re-surfaces exactly one park.
    if isinstance(first_result, SuspendedInteraction):
        # Propagated WHOLE — the park's resume owner rides with the sentinel, so whoever
        # claims it downstream still checks it owns it. Re-minting one here would drop that.
        return first_result
    failure = failed_result(first_result)
    if failure is not None:
        return failure
    # Render the templated expression to its jq program IMMEDIATELY before evaluating it; a
    # by-id text whose stored resource cannot be fetched raises out of the render.
    program = await render_templated_text(jq_expression)
    async with bound_view(await given_text_owner(jq_expression, "jq_expression")):
        jq_result = await run_jq_first(program, first_result)
    result = await tai42_app.tools.run_tool(next_tool_name, jq_result, offload_sync=True)
    return failed_result(result) or result
