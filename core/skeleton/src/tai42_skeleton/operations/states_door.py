"""The door every states operation runs its facet call through.

:func:`states_door` maps the store's typed errors (:mod:`tai42_contract.states.errors`) to the operation error the
adapter answers with — 501 not-configured, 404 not-found, 409 exists/in-use/conflict, 422 schema/subject/regime/
path/value, 412 narrowing-needs-confirmation — so one mapping governs every door; :func:`states_facet` is the
facet those calls go to.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from tai42_contract.errors import UnavailableError
from tai42_contract.states.errors import (
    AttachConflictError,
    DeclarationInUseError,
    DeferredCallRefusedError,
    InvalidPathError,
    NonAdditiveRedeclareError,
    RegimeViolationError,
    SchemaValidationError,
    StateExistsError,
    StateNotFoundError,
    StatePendingSaveFailedError,
    StatePendingSaveTimeoutError,
    StatesError,
    StatesNotConfiguredError,
    SubjectFoldError,
    SubjectRefusedError,
    TemplateExistsError,
    TemplateInUseError,
    TemplateValidationError,
    ValueValidationError,
)

from tai42_skeleton.app import instance
from tai42_skeleton.operations import ConflictError, NotFoundError, NotSupportedError, ValidationRejectedError
from tai42_skeleton.operations._paging import cursor_refusal

# The machine-readable code the states OFF refusal carries; the message is the store's own.
NOT_CONFIGURED_CODE = "states-not-configured"

# The store's typed errors → the operation error (hence HTTP status) the door answers.
# StatesNotConfiguredError is handled first (it carries the stable OFF code); every other
# class maps by exact type, so a new error class added upstream fails LOUDLY as a 500
# rather than being silently mis-mapped.
_ERROR_MAP: dict[type[StatesError], type] = {
    StateNotFoundError: NotFoundError,
    StateExistsError: ConflictError,
    NonAdditiveRedeclareError: ConflictError,
    DeclarationInUseError: ConflictError,
    SubjectFoldError: ConflictError,
    TemplateExistsError: ConflictError,
    TemplateInUseError: ConflictError,
    AttachConflictError: ConflictError,
    SubjectRefusedError: ValidationRejectedError,
    SchemaValidationError: ValidationRejectedError,
    InvalidPathError: ValidationRejectedError,
    ValueValidationError: ValidationRejectedError,
    RegimeViolationError: ValidationRejectedError,
    TemplateValidationError: ValidationRejectedError,
    StatePendingSaveFailedError: ConflictError,
    StatePendingSaveTimeoutError: UnavailableError,
    DeferredCallRefusedError: ValidationRejectedError,
}


@contextmanager
def states_door() -> Iterator[None]:
    """Translate the store's typed errors into the operation error the adapter maps to a status."""
    try:
        with cursor_refusal():
            yield
    except StatesNotConfiguredError as exc:
        raise NotSupportedError(str(exc), extra={"code": NOT_CONFIGURED_CODE}) from exc
    except StatesError as exc:
        mapped = _ERROR_MAP.get(type(exc))
        if mapped is None:
            raise
        # A structured payload the raiser attached (e.g. a reconcile refusal's orphan list)
        # rides onto the operation error body so a UI keys its follow-up on the data.
        raise mapped(str(exc), extra=exc.extra) from exc


def states_facet() -> Any:
    """The app's states facet."""
    return instance.app.states
