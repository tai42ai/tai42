"""The door every states operation runs its facet call through.

:func:`states_door` maps the store's typed errors (:mod:`tai42_contract.states.errors`) to the operation error the
adapter answers with — 501 not-configured, 404 not-found, 409 exists/in-use/conflict/narrows/migration-failed, 422
schema/subject/regime/path/value/migration-program, 503 a pending save not finished in time — so one mapping governs
every door; :func:`states_facet` is the facet those calls go to.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from tai42_contract.errors import UnavailableError
from tai42_contract.ownership import HeldNameGoneError
from tai42_contract.states import StateMigration
from tai42_contract.states.errors import (
    AttachConflictError,
    DeclarationInUseError,
    DeferredCallRefusedError,
    InvalidPathError,
    MigrationFailedError,
    MigrationProgramError,
    RegimeViolationError,
    SchemaNarrowsError,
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
from tai42_kit.utils.render import SchemaBodyError

from tai42_skeleton.app import instance
from tai42_skeleton.operations._paging import cursor_refusal
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.errors import ConflictError, NotFoundError, NotSupportedError, ValidationRejectedError

# The machine-readable code the states OFF refusal carries; the message is the store's own.
NOT_CONFIGURED_CODE = "states-not-configured"
# The codes that tell apart the refusals of a schema change (a re-declare, an attach, a detach, a template replace): a
# schema narrower than the stored records allow, a migration that failed on one of them, and a migration whose program
# was refused before it ran.
SCHEMA_NARROWS_CODE = "state-schema-narrows"
MIGRATION_FAILED_CODE = "state-migration-failed"
MIGRATION_PROGRAM_CODE = "state-migration-program"

# The store's typed errors → the operation error (hence HTTP status) the door answers.
# StatesNotConfiguredError is handled first (it carries the stable OFF code); every other
# class maps by exact type, so a new error class added upstream fails LOUDLY as a 500
# rather than being silently mis-mapped.
_ERROR_MAP: dict[type[StatesError], type] = {
    StateNotFoundError: NotFoundError,
    StateExistsError: ConflictError,
    SchemaNarrowsError: ConflictError,
    MigrationFailedError: ConflictError,
    MigrationProgramError: ValidationRejectedError,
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

# The machine-readable code a refusal carries beside the raiser's own payload, for the classes that share a status
# with others on the same door.
_ERROR_CODES: dict[type[StatesError], str] = {
    SchemaNarrowsError: SCHEMA_NARROWS_CODE,
    MigrationFailedError: MIGRATION_FAILED_CODE,
    MigrationProgramError: MIGRATION_PROGRAM_CODE,
}


@contextmanager
def states_door() -> Iterator[None]:
    """Translate the store's typed errors into the operation error the adapter maps to a status.

    A stored schema that does not read is a ``422``, and a name a record holds that is gone a ``404``.
    """
    try:
        with cursor_refusal():
            yield
    except StatesNotConfiguredError as exc:
        raise NotSupportedError(str(exc), extra={"code": NOT_CONFIGURED_CODE}) from exc
    except SchemaBodyError as exc:
        raise ValidationRejectedError(str(exc)) from exc
    except HeldNameGoneError as exc:
        raise NotFoundError(str(exc)) from exc
    except StatesError as exc:
        mapped = _ERROR_MAP.get(type(exc))
        if mapped is None:
            raise
        # A structured payload the raiser attached (e.g. a reconcile refusal's orphan list)
        # rides onto the operation error body so a UI keys its follow-up on the data.
        code = _ERROR_CODES.get(type(exc))
        extra = exc.extra if code is None else {**(exc.extra or {}), "code": code}
        raise mapped(str(exc), extra=extra) from exc


def parse_migration(migration: dict[str, Any] | None) -> StateMigration | None:
    """A request's ``migration`` object as the contract's model; ``422`` when it is not one."""
    if migration is None:
        return None
    return validate_body(StateMigration, migration, "migration", error=ValidationRejectedError)


def states_facet() -> Any:
    """The app's states facet."""
    return instance.app.states
