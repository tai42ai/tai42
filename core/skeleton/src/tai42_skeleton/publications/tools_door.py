"""The tools a published page calls: one call of a tool its publication lists.

Whoever reaches the address may call, so a call runs as what the publication's ownership names and never as the
visitor. A tool that may not run answers as one that is not there, whatever the cause: the cause is the owner's to
know, and is logged.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.secrets import mask_secrets
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.authz.execution import bind_execution_identity
from tai42_skeleton.authz.refusals import IdentityBindError
from tai42_skeleton.operations.adapter import read_json_object
from tai42_skeleton.operations.errors import BadRequestError, OperationFailedError, PermissionDeniedError
from tai42_skeleton.publications.doors import PUBLISHED_TOOLS_DOOR
from tai42_skeleton.states.api_context import live_door_scope
from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.tools.dispatch_gate import tools_in_reach
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError, typed_answer

if TYPE_CHECKING:
    from tai42_skeleton.publications.store import PublicationRecord

logger = logging.getLogger(__name__)


async def run_published_tool(
    request: Request, tool: str, *, record: PublicationRecord, tools: Sequence[str]
) -> Response:
    """Answer the call of ``tool`` that ``request`` makes on the publication ``record``, whose settings list ``tools``.

    The body is the JSON object of the tool's arguments. ``200`` holds the tool's result, each secret in it masked;
    ``404`` is a tool the publication does not list or what it runs as may not run; ``400`` is a body or arguments
    refused; ``500`` is the tool's own failure.
    """
    if tool not in tools:
        return _no_such_tool()
    ownership = record.ownership
    try:
        async with bind_execution_identity(
            ownership.runs_as,
            bound_fingerprint=ownership.runs_as_fingerprint,
            door=PUBLISHED_TOOLS_DOOR.name,
            owner=ownership.owner,
        ):
            return await _answer_as_bound(request, tool, publication=record.name)
    except IdentityBindError as refusal:
        logger.warning("publication %r: tool %r was not run: %s", record.name, tool, refusal)
        return _no_such_tool()


async def _answer_as_bound(request: Request, tool: str, *, publication: str) -> Response:
    """The answer of ``tool``, run on the arguments ``request`` carries as the bound identity."""
    from tai42_skeleton.app import instance

    if tool not in await tools_in_reach(instance.app, [tool]):
        logger.warning("publication %r: tool %r is out of the reach of what it runs as", publication, tool)
        return _no_such_tool()
    try:
        arguments = await read_json_object(request)
    except BadRequestError as refusal:
        return _error(400, refusal)
    try:
        result = await _run(tool, arguments)
    except Exception as failure:
        return _failure_answer(tool, failure, publication=publication)
    return JSONResponse({"data": mask_secrets(result)})


async def _run(tool: str, arguments: dict[str, Any]) -> Any:
    """The result of ``tool`` run on ``arguments``; a run that ends on anything but a result is a failure."""
    with live_door_scope(PUBLISHED_TOOLS_DOOR.name, None, attribute=True):
        outcome = await tai42_app.interactions.visit(
            target_name=tool,
            cancel=[],
            resume=[],
            start=lambda extras: tai42_app.tools.run_tool(
                tool, arguments, offload_sync=True, extras=extras, raise_failed_result=True
            ),
            extras={},
            receives_outcome=True,
        )
    if outcome.kind != "result":
        raise OperationFailedError(f"tool {tool!r} gave no result: a published call waits for no answer")
    return outcome.result


def _failure_answer(tool: str, failure: Exception, *, publication: str) -> Response:
    """The answer of a run of ``tool`` that raised ``failure``, called where it is caught."""
    answer = typed_answer(failure) or failure
    if isinstance(answer, PermissionDeniedError) or (isinstance(answer, UnknownToolError) and answer.tool_name == tool):
        logger.warning("publication %r: tool %r was refused: %s", publication, tool, answer)
        return _no_such_tool()
    if isinstance(answer, BadRequestError) or (
        isinstance(answer, ToolArgumentsRefusedError) and answer.tool_name == tool
    ):
        return _error(400, answer)
    logger.exception("publication %r: tool %r failed", publication, tool)
    return _error(500, answer)


def _no_such_tool() -> Response:
    return JSONResponse({"error": "no such tool"}, status_code=404)


def _error(status: int, error: Exception) -> Response:
    return JSONResponse({"error": error_text(error)}, status_code=status)
