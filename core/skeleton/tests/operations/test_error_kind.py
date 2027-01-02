"""Every stamped SKELETON exception resolves to its stable ``ErrorKind``, and a
projected op-tool ``ToolError`` recovers the underlying operation's kind through
the ``__cause__`` chain.

The projection raises ``ToolError(exc.message) from exc`` (see
``operations/projection.py``), erasing the operation's type at the tool edge; the
``__cause__`` walk in :func:`error_kind` is what lets a tool-edge consumer still
classify the failure. This pins that end to end.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.errors import ErrorKind, OperationError, UnavailableError, error_kind
from tai42_contract.manifest import ApiToolsConfig
from tests._fakes.served_routes import routes_serving_every_operation_of

from tai42_skeleton.exceptions.exceptions import TaiValidationError, TurnTimeoutError
from tai42_skeleton.interactions.helper import InteractionCancelledError, InteractionLimitError, InteractionTimeoutError
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
    PayloadTooLargeError,
    PermissionDeniedError,
    UpstreamError,
    ValidationRejectedError,
)
from tai42_skeleton.operations.projection import project_operations
from tai42_skeleton.operations.registry import OperationRegistry
from tai42_skeleton.tools.binding.errors import UnknownToolError

from .._fakes.projected_tools import ProjectedToolsRecorder

_STAMPED_SKELETON_ERRORS: list[tuple[BaseException, ErrorKind]] = [
    # operations/errors.py — beside each declared HTTP status
    (OperationError("x"), ErrorKind.UPSTREAM_ERROR),
    (ValidationRejectedError("x"), ErrorKind.BAD_INPUT),
    (BadRequestError("x"), ErrorKind.BAD_INPUT),
    (PayloadTooLargeError("x"), ErrorKind.BAD_INPUT),
    (NotFoundError("x"), ErrorKind.NOT_FOUND),
    (PermissionDeniedError("x"), ErrorKind.UNAUTHORIZED),
    (ForbiddenError("x"), ErrorKind.UNAUTHORIZED),
    (ConflictError("x"), ErrorKind.CONFLICT),
    (NotSupportedError("x"), ErrorKind.UNAVAILABLE),
    (UpstreamError("x"), ErrorKind.UPSTREAM_ERROR),
    (UnavailableError("x"), ErrorKind.UNAVAILABLE),
    (OperationFailedError("x"), ErrorKind.UPSTREAM_ERROR),
    # exceptions/exceptions.py
    (TaiValidationError("x"), ErrorKind.BAD_INPUT),
    (TurnTimeoutError("x"), ErrorKind.TIMED_OUT),
    # tools/binding.py
    (UnknownToolError("t"), ErrorKind.NOT_FOUND),
    # interactions/helper.py
    (InteractionTimeoutError("x"), ErrorKind.TIMED_OUT),
    (InteractionCancelledError("x"), ErrorKind.CANCELLED),
    (InteractionLimitError("x"), ErrorKind.UNAVAILABLE),
]


@pytest.mark.parametrize(
    ("exc", "expected"),
    _STAMPED_SKELETON_ERRORS,
    ids=lambda v: v if isinstance(v, ErrorKind) else type(v).__name__,
)
def test_stamped_skeleton_exception_resolves_to_its_kind(exc: BaseException, expected: ErrorKind):
    assert error_kind(exc) is expected


def test_projected_tool_error_resolves_via_cause():
    # Mirror test_projection.py: a projected op that raises a typed OperationError
    # surfaces a ToolError at the tool edge — but ``error_kind`` follows ``__cause__``
    # back to the operation's kind.
    reg = OperationRegistry()

    @operation(name="boom", summary="s", tags=["t"], errors=[ConflictError], registry=reg)
    async def boom():
        raise ConflictError("nope")

    app = SimpleNamespace(tools=ProjectedToolsRecorder())
    project_operations(app, ApiToolsConfig(), registry=reg, routes=routes_serving_every_operation_of(reg))
    wrapper = app.tools.registered["boom"]["function"]

    with pytest.raises(ToolError) as caught:
        asyncio.run(wrapper())

    tool_error = caught.value
    # The tool edge erased the type — a bare ToolError alone is unclassifiable...
    assert error_kind(ToolError("nope")) is ErrorKind.UNKNOWN
    # ...but the projected one carries the ConflictError as its cause.
    assert tool_error.__cause__ is not None
    assert error_kind(tool_error) is ErrorKind.CONFLICT


@pytest.mark.parametrize(
    "exc",
    [
        InteractionTimeoutError("unanswered"),
        InteractionLimitError("limit"),
        TurnTimeoutError("budget"),
        UnavailableError("busy"),
        NotSupportedError("nope"),
    ],
)
def test_skeleton_timeouts_and_unavailables_are_not_transport_errors(exc: BaseException):
    # Each keeps its TIMED_OUT/UNAVAILABLE kind and declares no transport marker.
    from tai42_contract.errors import is_transport_error

    assert error_kind(exc) in {ErrorKind.TIMED_OUT, ErrorKind.UNAVAILABLE}
    assert is_transport_error(exc) is False
