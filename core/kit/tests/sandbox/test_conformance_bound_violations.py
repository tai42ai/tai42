"""The bound, containment and marker checks have teeth: each FAILS loudly against a provider that
breaks exactly the property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_bounds` against deliberately
non-conformant fakes: one that runs past the exec output bound or miscounts the bytes it dropped,
answers a file a refused transfer never put, alters a stored file, lists nothing, or gets a
directory with no file.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import ClassVar

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import ExecResult

from tai42_kit.sandbox.conformance_bounds import (
    check_exec_output_bound,
    check_file_path_containment,
    check_put_file_bound,
    check_the_marker_is_the_platform_s,
)

from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    AlteringFileSandbox,
    EmptyDirectorySandbox,
    EmptyListingSandbox,
    FakeSandbox,
    FakeSandboxSession,
    PhantomFileSandbox,
    with_permissive_policy,
)


class _BoundIgnoringSession(FakeSandboxSession):
    """A session whose one-shot exec returns its whole output past the exec output bound."""

    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
        output_max_bytes: int,
    ) -> ExecResult:
        return await super().exec(
            argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=1 << 62
        )


class _BoundIgnoringSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _BoundIgnoringSession


class _DropMiscountingSession(FakeSandboxSession):
    """A session whose one-shot exec cut at the bound reports no byte dropped."""

    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
        output_max_bytes: int,
    ) -> ExecResult:
        result = await super().exec(
            argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=output_max_bytes
        )
        return result.model_copy(update={"output_bytes_dropped": 0})


class _DropMiscountingSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _DropMiscountingSession


async def test_a_one_shot_exec_that_runs_past_the_bound_is_caught() -> None:
    with pytest.raises(
        AssertionError, match="a one-shot exec's output past the bound was not cut and marked truncated"
    ):
        await check_exec_output_bound(with_permissive_policy(_BoundIgnoringSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_one_shot_exec_cut_at_the_bound_that_miscounts_its_drop_is_caught() -> None:
    with pytest.raises(AssertionError, match="a one-shot exec dropped 0 bytes, not the rest"):
        await check_exec_output_bound(with_permissive_policy(_DropMiscountingSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_file_answered_after_its_transfer_was_refused_is_caught() -> None:
    with pytest.raises(AssertionError, match="a refused transfer left its file"):
        await check_put_file_bound(with_permissive_policy(PhantomFileSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_read_through_an_absolute_path_that_does_not_give_back_the_bytes_put_is_caught() -> None:
    with pytest.raises(AssertionError, match="an absolute path inside the workspace did not resolve there"):
        await check_file_path_containment(with_permissive_policy(AlteringFileSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_listing_of_the_workspace_root_that_hides_a_file_is_caught() -> None:
    with pytest.raises(AssertionError, match="list_dir of the workspace root showed the marker or hid a file"):
        await check_the_marker_is_the_platform_s(with_permissive_policy(EmptyListingSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_directory_get_of_the_workspace_root_that_loses_a_file_is_caught() -> None:
    with pytest.raises(AssertionError, match="a directory get of the workspace root carried the marker or lost a file"):
        await check_the_marker_is_the_platform_s(
            with_permissive_policy(EmptyDirectorySandbox()), FAKE_CONFORMANCE_CONFIG
        )
