"""The files door's answer to each refusal of the sandbox contract, read by the kind its class carries."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
import tai42_contract.sandbox
from tai42_contract.errors import OperationError, UnavailableError
from tai42_contract.sandbox import (
    SandboxError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxNotATarStreamError,
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
    SandboxPutFileBoundError,
    SandboxRefusedError,
    SandboxSessionNotHeldError,
    SandboxVerbNotSupportedError,
)

from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    PayloadTooLargeError,
)
from tai42_skeleton.operations.sessions import session_files


def _contract_refusal_classes() -> list[type[SandboxRefusedError]]:
    found: list[type[SandboxRefusedError]] = []
    pending = [SandboxRefusedError]
    while pending:
        cls = pending.pop()
        if cls.__module__.startswith(tai42_contract.sandbox.__name__):
            found.append(cls)
        pending.extend(cls.__subclasses__())
    return found


def test_every_refusal_class_of_the_contract_carries_a_kind_the_door_answers() -> None:
    classes = _contract_refusal_classes()
    assert SandboxNotATarStreamError in classes
    unanswered = [cls.__name__ for cls in classes if cls.__tai_error_kind__ not in session_files._REFUSAL_ANSWERS]
    assert unanswered == []


@pytest.fixture
def record(monkeypatch: pytest.MonkeyPatch) -> Any:
    async def marked(session_id: str) -> bool:
        return True

    monkeypatch.setattr(session_files, "mark_files_act", marked)
    return SimpleNamespace(id="s1", idle_shutdown_seconds=60)


async def _refused(exc: SandboxError) -> None:
    raise exc


@pytest.mark.parametrize(
    ("refusal", "answer", "text"),
    [
        (SandboxPathOutsideWorkspaceError("../x", "/workspace"), BadRequestError, "path leaves the workspace"),
        (SandboxPlatformPathError(".tai42-session"), BadRequestError, "path skills is the platform's"),
        (
            SandboxPutFileBoundError(2, 1),
            PayloadTooLargeError,
            "the transfer exceeds TAI_SANDBOX_PUT_FILE_MAX_BYTES (1)",
        ),
        (SandboxFileNotFoundError("skills"), NotFoundError, "skills is not in the workspace"),
        (SandboxIsADirectoryError("skills"), BadRequestError, "path 'skills' is a directory"),
        (
            SandboxNotATarStreamError("truncated header"),
            BadRequestError,
            "the directory transfer is not a tar stream: truncated header",
        ),
        (SandboxRefusedError("path 'skills' lies under a file"), ConflictError, "path 'skills' lies under a file"),
        (SandboxSessionNotHeldError("s1"), ConflictError, "sandbox session s1 is not held by this worker"),
        (
            SandboxVerbNotSupportedError("list_dir", "SomeSandbox"),
            NotSupportedError,
            "list_dir: not supported by SomeSandbox",
        ),
        (SandboxError("boom"), UnavailableError, "the transfer was interrupted: boom"),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else None,
)
async def test_a_refusal_is_answered_by_its_kind_and_a_failure_as_the_interrupted_transfer(
    record: Any, refusal: SandboxError, answer: type[OperationError], text: str
) -> None:
    with pytest.raises(answer) as answered:
        await session_files._transfer(record, "skills", _refused(refusal))
    assert type(answered.value) is answer
    assert str(answered.value) == text
    assert answered.value.__cause__ is refusal
