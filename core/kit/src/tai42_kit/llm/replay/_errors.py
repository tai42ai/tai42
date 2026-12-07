"""What recording and replaying model calls refuses."""

from langchain_core.exceptions import ModelError
from tai42_contract.errors import ErrorKind


class ModelCallNotRecordedError(ModelError):
    """A call made under ``MODEL_REPLAY_MODE=replay`` has no recording.

    A ``ModelError`` is not retryable, so LangChain's agent middleware raises it at once.
    """

    __tai_error_kind__ = ErrorKind.NOT_FOUND


class ModelReplayFormatError(ValueError):
    """A recording is written in a format version this package does not read."""


class ModelReplayKeyError(ValueError):
    """A call carries a value JSON cannot render, so it has no key."""


class ModelReplayUnsupportedError(ValueError):
    """A replay mode met a call it cannot record: one made outside the kit's models, or one with several answers."""
