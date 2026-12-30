"""The error types of the store and content-load doors.

A refusal the operations door answers with a status carries the contract's ``ErrorKind``
(``__tai_error_kind__``), so a caller with no HTTP door classifies it the same way.
:class:`NoStorageProviderError` and :class:`StoredFileHoldUnreadableError` carry their status
themselves: every door reaches storage through the resource manager or the provider lookup, not
only the operations door, so each condition answers the same ``501`` wherever it is raised.
"""

from collections.abc import Sequence
from typing import ClassVar

from tai42_contract.errors import ErrorKind, OperationError
from tai42_contract.template import TemplateNotFoundError
from tai42_contract.tools import ReferenceHolder

# The machine-readable code every content load answers when the skeleton's ``files``
# extra is not installed; the message is the install line.
FILES_NOT_CONFIGURED_CODE = "files-not-configured"

NO_PROVIDER_MESSAGE = "storage needs a storage-provider plugin"
"""What every door answers when no storage provider is registered."""


class NoStorageProviderError(OperationError):
    """No storage provider is registered, so no stored object can be read or written.

    The skeleton ships no storage backend (dead by default): a capability the deployment
    lacks until a storage-provider plugin is installed, so the ``501`` with
    :data:`NO_PROVIDER_MESSAGE`, never a silent no-op.
    """

    status: ClassVar[int] = 501
    # A missing capability, classified as the operations layer's ``501`` is.
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UNAVAILABLE

    def __init__(self) -> None:
        """Build the error with :data:`NO_PROVIDER_MESSAGE`."""
        super().__init__(NO_PROVIDER_MESSAGE)


class IncludeNotFoundError(TemplateNotFoundError):
    """A text includes a stored id that is not stored, or that whoever the include is asked as may not use."""

    def __init__(self, message: str, include_id: str) -> None:
        """Say ``message`` of the include ``include_id``."""
        super().__init__(message)
        self.include_id = include_id


class HoldersRefusalError(Exception):
    """A store change refused over the stored objects that hold what it would change.

    ``head`` says what cannot be changed; ``holders`` are every place that refuses it, in the
    referees' order. Nothing was changed.
    """

    __tai_error_kind__ = ErrorKind.CONFLICT

    def __init__(self, head: str, holders: Sequence[ReferenceHolder]) -> None:
        """Refuse the change ``head`` names over ``holders``."""
        self.head = head
        self.holders = list(holders)
        super().__init__("\n".join([head, *(holder.summary for holder in self.holders)]))


class StoredObjectHeldError(HoldersRefusalError):
    """A delete refused because stored objects still name what it would remove."""


class HolderUnreadableError(Exception):
    """A delete refused because a holder of what it would remove could not be read.

    The text carries only the fault's type name, never its message (a settings validation
    error quotes the value); the fault is the cause. Nothing was deleted.
    """

    __tai_error_kind__ = ErrorKind.UPSTREAM_ERROR

    def __init__(self, head: str, fault_type: str) -> None:
        """Refuse the delete ``head`` names because a holder raised a ``fault_type``."""
        self.head = head
        super().__init__(f"{head}: a holder could not be read ({fault_type})")


class StoredFileHoldUnreadableError(OperationError):
    """A stored-file delete refused in a process whose holders' readers no start armed.

    What holds a stored file is read by referees a started app registers; a process that never
    started cannot tell held from free, so nothing is deleted.
    """

    status: ClassVar[int] = 501
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UNAVAILABLE

    def __init__(self) -> None:
        """Build the error with its fixed text."""
        super().__init__("stored files cannot be deleted here: what holds them is read only by a running server")


class PartialDirectoryDeleteError(Exception):
    """A directory delete failed once the provider had begun deleting.

    Some, none or all of the objects under ``path`` may be gone, and which is unknown. The
    render state under the directory is evicted; the provider's failure is the cause.
    """

    def __init__(self, path: str, fault: BaseException) -> None:
        """Report the failed delete of directory ``path`` the provider raised ``fault`` for."""
        self.path = path
        super().__init__(f"directory '{path}' delete failed after deletion began: {type(fault).__name__}: {fault}")


class FilesNotConfiguredError(Exception):
    """A content load refused because the skeleton's ``files`` extra is not installed.

    The message is the install line.
    """

    __tai_error_kind__ = ErrorKind.UNAVAILABLE
    code = FILES_NOT_CONFIGURED_CODE


class SourceRefusedError(ValueError):
    """A source address no content is read from.

    Raised for a scheme other than ``http(s)`` and ``data``, an address that does not parse, a
    ``data:`` address without its content, and an address the URL guard refuses. The message is the
    reason. The address is the problem, so it is a client error; a failure of a server the address
    reaches is NOT this type.
    """


class ContentNotLoadableError(ValueError):
    """Loaded bytes cannot be turned into text or media by :meth:`ResourceManager.load_file`.

    Raised for bytes of a type no loader handles, bytes over the
    ``FILE_LOADING_MAX_BYTES`` cap, bytes detected as text that are not UTF-8 (a
    strict decode, never a lossy substitution), and an extracting handler's failure on
    the stored bytes (an encrypted or truncated PDF, a ragged CSV; the parser's error is
    the cause). The content is the problem, so it is
    a client error on every door that loads content; genuine storage/transport
    failures are NOT this type and keep propagating.
    """
