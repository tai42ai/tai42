"""Errors the subject-keyed state store raises.

Each stamps its transport-neutral :class:`~tai42_contract.errors.ErrorKind`; the
door status the operations layer surfaces is noted per class (501 not configured,
404 not found, 409 exists / in use / conflict / a narrowing re-declare / a failed
migration / a failed pending save, 422 schema / subject / regime / path / value /
migration program / a refused deferred call, 503 a pending save that did not finish
in time). Every path raises loudly — the store has no silent no-op.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.errors import ErrorKind


class StatesError(Exception):
    """Base class for every state-store error.

    ``extra`` is an OPTIONAL structured payload a raiser attaches for the door to surface
    on the error body beside the message (e.g. the orphan list of a reconcile refusal), so
    a UI keys its follow-up on the data, not on the prose. The message stays authoritative;
    ``extra`` never replaces it.
    """

    # A bare store fault carries no more specific classification.
    __tai_error_kind__ = ErrorKind.UPSTREAM_ERROR

    def __init__(self, *args: object, extra: dict[str, Any] | None = None) -> None:
        """Build the error with the usual message ``args`` plus an optional ``extra`` payload for the door."""
        super().__init__(*args)
        self.extra: dict[str, Any] | None = extra


class StatesNotConfiguredError(StatesError):
    """The ``states`` component's database is unbound (501 ``states-not-configured``).

    Every read and write refuses rather than serving an empty document.
    """

    # A capability this deployment cannot serve until its database is bound.
    __tai_error_kind__ = ErrorKind.UNAVAILABLE


class StateNotFoundError(StatesError):
    """No declaration exists for the named state (404)."""

    __tai_error_kind__ = ErrorKind.NOT_FOUND


class StateExistsError(StatesError):
    """A declaration named an existing state without ``replace`` (409).

    The existing name rides on the message so the caller can offer a re-declare.
    """

    __tai_error_kind__ = ErrorKind.CONFLICT


class SubjectRefusedError(StatesError):
    """A subject was refused (422).

    The message names which rule fired: an undeclared kind, an empty key, an
    unknown person, or a person whose target does not match the subject's.
    """

    __tai_error_kind__ = ErrorKind.BAD_INPUT


class SchemaValidationError(StatesError):
    """A declaration schema is not a valid object-rooted JSON Schema (422)."""

    __tai_error_kind__ = ErrorKind.BAD_INPUT


class SchemaNarrowsError(StatesError):
    """A change of a state's effective schema removes or narrows what stored records may hold (409).

    Raised by a re-declare, an attach, a detach and a template replace while records exist, when the new
    schema removes or narrows a field or a stored record does not fit it. The records must be erased or
    corrected first, or the change must carry a :class:`~tai42_contract.states.StateMigration` that
    rewrites them. ``extra`` names the ``state`` and the ``reasons``, and the ``template`` and ``path`` of
    the attachment when one is what changed.
    """

    __tai_error_kind__ = ErrorKind.CONFLICT


class MigrationProgramError(StatesError):
    """A migration was refused before it ran (422).

    Its jq program does not compile, or the state is not declared, so there is nothing to migrate from.
    """

    __tai_error_kind__ = ErrorKind.BAD_INPUT


class MigrationFailedError(StatesError):
    """A migration failed on a stored document, and the whole schema change was rolled back (409).

    The program raised, ran past its budget, did not emit exactly one JSON object, or emitted one the
    new effective schema refuses. ``extra`` names the ``state``, the first such record's ``subject``
    (``target_kind``, ``target_name``, ``kind``, ``key``) and the ``reason``, and the ``template`` and
    ``path`` of the attachment when one is what changed.
    """

    __tai_error_kind__ = ErrorKind.CONFLICT


class DeclarationInUseError(StatesError):
    """A state's delete or change was refused because a consumer, a record or a pending save still uses it (409)."""

    __tai_error_kind__ = ErrorKind.CONFLICT


class InvalidPathError(StatesError):
    """An op path is malformed or structurally impossible against the document (422)."""

    __tai_error_kind__ = ErrorKind.BAD_INPUT


class ValueValidationError(StatesError):
    """The document, after applying the ops, does not validate against the effective schema (422).

    The message names the offending JSON path.
    """

    __tai_error_kind__ = ErrorKind.BAD_INPUT


class RegimeViolationError(StatesError):
    """A write's SHAPE violates an attached path's regime (422).

    A whole-path ``set``/``remove`` over a ``composing`` path. The message names the path.
    """

    __tai_error_kind__ = ErrorKind.BAD_INPUT


class SubjectFoldError(StatesError):
    """A subject fold was refused (409).

    A self-fold, a cycle, a conflicting re-fold, or a merge whose combined
    document does not validate. The whole fold aborts.
    """

    __tai_error_kind__ = ErrorKind.CONFLICT


class TemplateValidationError(StatesError):
    """A state-template document, or an attachment's declaration values against it, violates a structural rule (422).

    The message names the offending rule and path.
    """

    __tai_error_kind__ = ErrorKind.BAD_INPUT


class TemplateExistsError(StatesError):
    """A template upload named an existing template without ``replace`` (409).

    The existing name rides on the message so the caller can offer an overwrite.
    """

    __tai_error_kind__ = ErrorKind.CONFLICT


class TemplateInUseError(StatesError):
    """A template delete or replace was refused (409).

    A delete because the template is still attached, or a replace that no longer
    validates against one of its live attachments.
    """

    __tai_error_kind__ = ErrorKind.CONFLICT


class AttachConflictError(StatesError):
    """Composing the effective schema hit an overlapping path (409).

    Two attachment fragments landed at overlapping paths, or an attachment
    landed where the base schema already carries the property. The message names
    the colliding path. Also raised for an attach whose program would share its jq
    library function's name with another attachment's; the message names both where
    every state that makes it is the caller's, else only counts those of others.
    """

    __tai_error_kind__ = ErrorKind.CONFLICT


class StatePendingSaveFailedError(StatesError):
    """A subject's pending save failed; the subject is held until an operator retries or discards it (409).

    ``save_id`` names the FAILED save (for a save held behind it, the failed one it waits on) and
    rides on ``extra``.
    """

    __tai_error_kind__ = ErrorKind.CONFLICT

    def __init__(self, *args: object, save_id: str) -> None:
        """Build the error naming the failed ``save_id``."""
        super().__init__(*args, extra={"save_id": save_id})
        self.save_id = save_id


class StatePendingSaveTimeoutError(StatesError):
    """A subject's pending save did not finish within the drain timeout (503).

    ``save_id`` names the save still working and rides on ``extra``.
    """

    __tai_error_kind__ = ErrorKind.UNAVAILABLE

    def __init__(self, *args: object, save_id: str) -> None:
        """Build the error naming the still-working ``save_id``."""
        super().__init__(*args, extra={"save_id": save_id})
        self.save_id = save_id


class DeferredCallRefusedError(StatesError):
    """A call deferred after the reply was refused (422).

    The tool is unknown, its arguments are not plain JSON, or the call parked for an answer.
    """

    __tai_error_kind__ = ErrorKind.BAD_INPUT


class OutcomeWriteRefusedError(StatesError):
    """A write or call on the reply's outcome was refused at stage (422).

    The run has no reply whose outcome could arrive (no state context, no turn id, or a
    deferred call), or the write or call cannot take the outcome: a write names
    no update ``template_jq`` program or its input is not an object, or its input or the call's
    arguments already carry the outcome key.
    """

    __tai_error_kind__ = ErrorKind.BAD_INPUT
