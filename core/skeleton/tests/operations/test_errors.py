"""Each declared operation error class maps to its HTTP status."""

from __future__ import annotations

import pytest
from tai42_contract.errors import OperationError, UnavailableError

from tai42_skeleton.config.errors import OrphanEnvWriteError
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    OperationFailedError,
    PermissionDeniedError,
    ValidationRejectedError,
    operator_message,
    translate_orphan_env_write,
)


@pytest.mark.parametrize(
    ("cls", "status"),
    [
        (BadRequestError, 400),
        (PermissionDeniedError, 403),
        (NotFoundError, 404),
        (ConflictError, 409),
        (ValidationRejectedError, 422),
        (UnavailableError, 503),
        (OperationFailedError, 500),
        (OperationError, 500),
    ],
)
def test_error_class_status(cls, status):
    exc = cls("boom")
    assert exc.status == status
    assert exc.message == "boom"
    assert str(exc) == "boom"
    assert isinstance(exc, OperationError)


def test_operator_message_of_an_exception_without_notes_is_its_text() -> None:
    assert operator_message(RuntimeError("the step failed")) == "the step failed"


def test_operator_message_renders_each_note_after_the_text_in_the_order_added() -> None:
    exc = RuntimeError("the step failed")
    exc.add_note("first context")
    exc.add_note("second context")

    assert operator_message(exc) == "the step failed\nfirst context\nsecond context"


def _unwritten_manifest(*settings: str) -> OrphanEnvWriteError:
    return OrphanEnvWriteError("The manifest was not written: disk full", settings=settings, rerun=True)


def test_an_unwritten_manifest_answers_what_stays_stored() -> None:
    with pytest.raises(OperationFailedError) as caught, translate_orphan_env_write():
        raise _unwritten_manifest("KEY", "OTHER")

    assert caught.value.message == (
        "The manifest was not written: disk full\n"
        "The settings written before it stay as written: KEY, OTHER.\n"
        "Run the same change again to write the manifest."
    )


def test_an_unwritten_manifest_whose_settings_were_taken_back_says_so_and_keeps_its_notes() -> None:
    failure = _unwritten_manifest("KEY")
    failure.add_note("the previous plugin environment was restored")

    with pytest.raises(OperationFailedError) as caught, translate_orphan_env_write(taken_back=True):
        raise failure

    assert caught.value.message == (
        "The manifest was not written: disk full\n"
        "The values given were taken out again.\n"
        "the previous plugin environment was restored"
    )


def test_an_unwritten_manifest_with_no_setting_given_says_nothing_of_values() -> None:
    failure = OrphanEnvWriteError("The manifest was not written: disk full", settings=(), rerun=False)

    with pytest.raises(OperationFailedError) as caught, translate_orphan_env_write(taken_back=True):
        raise failure

    assert caught.value.message == "The manifest was not written: disk full"
