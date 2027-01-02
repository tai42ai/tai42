"""The mid-form reaction error family the contract's ``react`` facet raises."""

from __future__ import annotations

import pytest

import tai42_contract.interactions as interactions
from tai42_contract.interactions import (
    FORM_REACTION_REASON_MAX_CHARS,
    FormReactionClosedError,
    FormReactionError,
    FormReactionHandlerError,
    FormReactionRequestError,
)


def test_the_base_carries_its_reason_as_the_message():
    error = FormReactionError("the form could not refresh")
    assert error.reason == "the form could not refresh"
    assert str(error) == "the form could not refresh"


@pytest.mark.parametrize("cls", [FormReactionClosedError, FormReactionRequestError])
def test_each_door_error_is_a_reaction_error_carrying_its_reason(cls: type[FormReactionError]):
    error = cls("this form is not open")
    assert isinstance(error, FormReactionError)
    assert error.reason == "this form is not open"
    assert str(error) == "this form is not open"


def test_a_failed_handler_s_error_says_how_it_failed_and_tells_the_person_nothing(caplog: pytest.LogCaptureFixture):
    failure = "reaction handler 'x' failed: " + "y" * FORM_REACTION_REASON_MAX_CHARS
    error = FormReactionHandlerError(failure)
    assert isinstance(error, FormReactionError)
    assert (str(error), error.reason) == (failure, "")
    assert caplog.records == []


@pytest.mark.parametrize(
    "name",
    [
        "FORM_REACTION_REASON_MAX_CHARS",
        "FormReactionError",
        "FormReactionClosedError",
        "FormReactionRequestError",
        "FormReactionHandlerError",
    ],
)
def test_the_family_is_exported_from_the_interactions_package(name: str):
    assert name in interactions.__all__


def test_a_reason_at_the_bound_is_kept_whole():
    reason = "r" * FORM_REACTION_REASON_MAX_CHARS
    error = FormReactionRequestError(reason)
    assert error.reason == reason
    assert str(error) == reason


def test_a_reason_past_the_bound_is_shortened_for_the_person_and_logged_by_its_length_alone(
    caplog: pytest.LogCaptureFixture,
):
    typed = "typed-by-a-person"
    reason = typed + "x" * (FORM_REACTION_REASON_MAX_CHARS + 50 - len(typed))
    with caplog.at_level("WARNING", logger="tai42_contract.interactions.models.reaction_errors"):
        error = FormReactionRequestError(reason)
    assert len(error.reason) == FORM_REACTION_REASON_MAX_CHARS
    assert error.reason == reason[: FORM_REACTION_REASON_MAX_CHARS - 1] + "\u2026"
    assert str(error) == reason
    (record,) = caplog.records
    assert record.getMessage() == (
        "FormReactionRequestError reason is 550 characters, over the 500-character bound; the person sees it shortened"
    )
    assert typed not in repr(vars(record))
