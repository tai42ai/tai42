"""The files door's answer to each refusal of the sandbox contract, read by the kind its class carries, and to an act
on a sleeping session whose kind is not installed."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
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
    SandboxSessionNotFoundError,
    SandboxVerbNotSupportedError,
)

from tai42_skeleton.operations.errors import (
    REFUSAL_ANSWERS_BY_KIND,
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    PayloadTooLargeError,
)
from tai42_skeleton.operations.sessions import session_files
from tai42_skeleton.sessions.actor import compute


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
    unanswered = [cls.__name__ for cls in classes if cls.__tai_error_kind__ not in REFUSAL_ANSWERS_BY_KIND]
    assert unanswered == []


@pytest.fixture
def record(monkeypatch: pytest.MonkeyPatch) -> Any:
    async def marked(session_id: str) -> bool:
        return True

    monkeypatch.setattr(session_files, "mark_files_act", marked)
    return SimpleNamespace(id="s1", idle_seconds=60)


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
        (
            SandboxRefusedError("session sbx-1 is asleep: its compute is not up"),
            ConflictError,
            "session sbx-1 is asleep: its compute is not up",
        ),
        (SandboxSessionNotFoundError("sbx-1"), NotFoundError, "sandbox session 'sbx-1' not found"),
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


class _UnreachedCompute:
    """A provider that cannot read what the row records of its compute."""

    async def get_session(self, session_id: str) -> Any:
        raise SandboxError(f"the compute the row {session_id} records could not be reached: gone")


@pytest.mark.parametrize("fails_at", ["the read of the compute's state", "the read of the handle"])
async def test_a_compute_the_provider_cannot_reach_is_the_interrupted_transfer(
    record: Any, monkeypatch: pytest.MonkeyPatch, fails_at: str
) -> None:
    record.state, record.sandbox_session_id = "idle", "sbx-1"

    async def reached(session_id: str) -> Any:
        return record

    async def newest(session_id: str) -> int:
        return 1

    async def running(sandbox_session_id: str | None) -> str:
        return "running"

    sandboxes = SimpleNamespace(require_sandbox=_UnreachedCompute)
    for module in (session_files, compute):
        monkeypatch.setattr(module, "tai42_app", SimpleNamespace(sandboxes=sandboxes))
    monkeypatch.setattr(session_files, "reached_session", reached)
    monkeypatch.setattr(session_files, "newest_event_seq", newest)
    monkeypatch.setattr(session_files, "_reread", reached)
    monkeypatch.setattr(session_files, "_refuse_by_state", lambda record, *, put: None)
    if fails_at == "the read of the handle":
        monkeypatch.setattr(session_files, "compute_state", running)
    with pytest.raises(UnavailableError) as answered:
        await session_files.get_session_file("s1", "notes.txt")
    assert str(answered.value) == (
        "the transfer was interrupted: the compute the row sbx-1 records could not be reached: gone"
    )


async def test_an_act_on_a_sleeping_session_whose_kind_is_not_installed_is_refused_with_no_wake_written(
    record: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    record.state, record.sandbox_session_id, record.kind = "idle", "sbx-1", "gone_kind"
    written: list[str] = []

    async def reached(session_id: str) -> Any:
        return record

    async def newest(session_id: str) -> int:
        return 1

    async def asleep(sandbox_session_id: str | None) -> str:
        return "asleep"

    @asynccontextmanager
    async def session_write() -> AsyncIterator[Any]:
        async def write_command(session_id: str, kind: str, payload: dict[str, Any]) -> None:
            written.append(kind)

        yield SimpleNamespace(write_command=write_command)

    async def held_by_none(session_id: str) -> None:
        return None

    async def never_ends(session_id: str, after: int, ends: Any) -> Any:
        raise AssertionError("the act waited on a wake no worker executes")

    monkeypatch.setattr(session_files, "reached_session", reached)
    monkeypatch.setattr(session_files, "newest_event_seq", newest)
    monkeypatch.setattr(session_files, "_reread", reached)
    monkeypatch.setattr(session_files, "_refuse_by_state", lambda record, *, put: None)
    monkeypatch.setattr(session_files, "compute_state", asleep)
    monkeypatch.setattr(session_files, "session_write", session_write)
    monkeypatch.setattr(session_files, "hold_and_serve", held_by_none)
    monkeypatch.setattr(session_files, "_waited", never_ends)

    with pytest.raises(ConflictError) as refused:
        await session_files.list_session_files("s1", ".")

    assert str(refused.value) == "session s1 is asleep and cannot wake: kind gone_kind is not installed"
    assert written == []
