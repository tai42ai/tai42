"""The kit's refusals whose text a caller reads as it stands."""

import pytest
from tai42_contract.errors import CallerFacingError

from tai42_kit.db import (
    ChecksumMismatchError,
    DatabaseNotConfiguredError,
    MigrationDiscoveryError,
    SchemaOutOfDateError,
)
from tai42_kit.settings import NotConfiguredError, UnknownOwnedSettingError


@pytest.mark.parametrize(
    "refusal",
    [
        ChecksumMismatchError,
        DatabaseNotConfiguredError,
        MigrationDiscoveryError,
        NotConfiguredError,
        SchemaOutOfDateError,
        UnknownOwnedSettingError,
    ],
)
def test_the_refusal_is_written_for_the_caller(refusal: type[Exception]):
    assert issubclass(refusal, CallerFacingError)
