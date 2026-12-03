"""The conformance harness: a config refuses a refused verb the suite does not know, a reader's
handle has no runtime to hand a case, a refusal is asserted to be one, naming the provider, and a
kept file is asserted to come back as it was put."""

from __future__ import annotations

import pytest
from tai42_contract.sandbox import SandboxError, SandboxFileNotFoundError, SandboxVerbNotSupportedError

from tai42_kit.sandbox.conformance_harness import (
    conformance_spec,
    expect_file_as_put,
    expect_refused,
    held_runtime,
)

from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    AlteringFileSandbox,
    FakeSandbox,
    ReadFailingSandbox,
    fake_config,
    with_permissive_policy,
)

_CLAUSE = "a kept file did not come back as it was put"


async def _done() -> None:
    return None


async def _refused_by(provider: str) -> None:
    raise SandboxVerbNotSupportedError("sleep_session", provider)


def test_a_config_naming_a_refused_verb_the_suite_does_not_know_is_refused() -> None:
    sandbox = FakeSandbox()
    with pytest.raises(ValueError, match=r"refused_verbs names verbs the suite does not know: \['teleport'\]"):
        fake_config(sandbox, refused_verbs=frozenset({"sleep_session", "teleport"}))


async def test_a_reader_s_handle_has_no_runtime_to_hand_a_case() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(conformance_spec(FAKE_CONFORMANCE_CONFIG))
    try:
        reader = await with_permissive_policy(sandbox.peer()).get_session(session.id)
        with pytest.raises(AssertionError, match="the creating worker does not hold the session it created"):
            held_runtime(reader)
    finally:
        await session.destroy()


async def test_a_refusal_naming_the_provider_passes() -> None:
    await expect_refused(FakeSandbox(), "sleep_session", _refused_by("FakeSandbox"))


async def test_a_refusal_naming_another_provider_is_caught() -> None:
    with pytest.raises(AssertionError, match="the refusal of sleep_session does not name the provider"):
        await expect_refused(FakeSandbox(), "sleep_session", _refused_by("OtherSandbox"))


async def test_a_verb_named_refused_that_runs_is_caught() -> None:
    with pytest.raises(AssertionError, match="sleep_session is named refused for the provider but was not refused"):
        await expect_refused(FakeSandbox(), "sleep_session", _done())


async def _read_kept_file_on(sandbox: FakeSandbox, *, put: bool) -> None:
    session = await with_permissive_policy(sandbox).create_session(conformance_spec(FAKE_CONFORMANCE_CONFIG))
    try:
        if put:
            await session.put_file("kept.txt", b"kept")
        await expect_file_as_put(session, "kept.txt", b"kept", _CLAUSE)
    finally:
        await session.destroy()


async def test_a_file_that_comes_back_as_put_passes() -> None:
    await _read_kept_file_on(FakeSandbox(), put=True)


async def test_a_missing_file_breaks_the_clause_from_its_error() -> None:
    with pytest.raises(AssertionError, match=f"^{_CLAUSE}$") as caught:
        await _read_kept_file_on(FakeSandbox(), put=False)
    assert isinstance(caught.value.__cause__, SandboxFileNotFoundError)


async def test_a_file_that_comes_back_altered_breaks_the_clause() -> None:
    with pytest.raises(AssertionError, match=f"^{_CLAUSE}$") as caught:
        await _read_kept_file_on(AlteringFileSandbox(), put=True)
    assert caught.value.__cause__ is None


async def test_a_read_failing_otherwise_propagates_its_failure() -> None:
    with pytest.raises(SandboxError, match=r"^the read failed$"):
        await _read_kept_file_on(ReadFailingSandbox(), put=True)
