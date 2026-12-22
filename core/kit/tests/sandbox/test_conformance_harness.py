"""The conformance harness: a config refuses a refused verb the suite does not know and a provider
preparing environments with no template, a session's runtime is its compute's on every worker, a
peer keeps its ledger on the config's Redis, a refusal is asserted to be one, naming the provider
or of its class and text, a failure to be the one made, a kept file is asserted to come back as it
was put and an exec to exit 0, and the ledger is kept on a given client for a block and on the one
before it after; a tar holds each entry as given and refuses a value its kind does not take."""

from __future__ import annotations

import dataclasses
import io
import tarfile

import fakeredis
import pytest
from tai42_contract.sandbox import (
    SandboxActsFailedError,
    SandboxError,
    SandboxFileNotFoundError,
    SandboxRefusedError,
    SandboxSessionNotFoundError,
    SandboxVerbNotSupportedError,
)

from tai42_kit.sandbox.conformance_harness import (
    conformance_spec,
    expect_exec_works,
    expect_failure,
    expect_file_as_put,
    expect_refusal,
    expect_refused,
    ledger_on,
    peer_of,
    runtime_of,
    tar_of,
    with_permissive_policy,
)
from tai42_kit.sandbox.ledger import LedgerStore
from tai42_kit.sandbox.settings import SandboxSettings

from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    AlteringFileSandbox,
    CommandFailingSandbox,
    FakeSandbox,
    ReadFailingSandbox,
    fake_config,
    session_spec,
)

_CLAUSE = "a kept file did not come back as it was put"


async def _done() -> None:
    return None


async def _refused_by(provider: str) -> None:
    raise SandboxVerbNotSupportedError("list_dir", provider)


def test_a_config_naming_a_refused_verb_the_suite_does_not_know_is_refused() -> None:
    sandbox = FakeSandbox()
    with pytest.raises(ValueError, match=r"refused_verbs names verbs the suite does not know: \['teleport'\]"):
        fake_config(sandbox, refused_verbs=frozenset({"list_dir", "teleport"}))


def test_a_config_of_a_provider_preparing_environments_that_names_no_template_is_refused() -> None:
    sandbox = FakeSandbox()
    assert sandbox.facets.environment is not None
    with pytest.raises(
        ValueError, match=r"^the provider prepares environments and the config names no environment template$"
    ):
        fake_config(sandbox, environment_template=None)


async def test_a_session_s_runtime_is_the_one_of_its_compute_on_every_worker() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec())
    theirs = await with_permissive_policy(sandbox.peer()).get_session(session.id)
    assert await runtime_of(theirs) is await runtime_of(session)


async def test_a_refusal_naming_the_provider_passes() -> None:
    await expect_refused(FakeSandbox(), "list_dir", _refused_by("FakeSandbox"))


async def test_a_refusal_naming_another_provider_is_caught() -> None:
    with pytest.raises(AssertionError, match="the refusal of list_dir does not name the provider"):
        await expect_refused(FakeSandbox(), "list_dir", _refused_by("OtherSandbox"))


async def test_a_verb_named_refused_that_runs_is_caught() -> None:
    with pytest.raises(AssertionError, match="list_dir is named refused for the provider but was not refused"):
        await expect_refused(FakeSandbox(), "list_dir", _done())


async def _raise(error: BaseException) -> None:
    raise error


def test_a_peer_keeps_its_ledger_on_the_config_s_redis() -> None:
    config = dataclasses.replace(FAKE_CONFORMANCE_CONFIG, redis_url="redis://peer.test:6379/3")
    assert peer_of(config).sandbox_settings().redis_url == "redis://peer.test:6379/3"


async def test_a_refusal_of_its_class_and_text_passes() -> None:
    gone = SandboxSessionNotFoundError("sbx-1")
    await expect_refusal(_raise(gone), "a read", str(gone), refusal=SandboxSessionNotFoundError)


@pytest.mark.parametrize(
    ("raised", "caught"),
    [
        (None, "a read was not refused"),
        (SandboxSessionNotFoundError("sbx-2"), "the refusal of a read does not carry the contract's text"),
        (SandboxRefusedError("no"), "a read was refused as a SandboxRefusedError, not a SandboxSessionNotFoundError"),
        (SandboxError("down"), "a read raised a failure, not a refusal"),
    ],
)
async def test_a_call_not_refused_as_it_should_be_is_caught(raised: SandboxError | None, caught: str) -> None:
    call = _done() if raised is None else _raise(raised)
    with pytest.raises(AssertionError, match=f"^{caught}"):
        await expect_refusal(
            call, "a read", str(SandboxSessionNotFoundError("sbx-1")), refusal=SandboxSessionNotFoundError
        )


async def test_the_failure_made_passes_as_itself_as_a_cause_and_among_several() -> None:
    made = SandboxError("made")
    caused = SandboxError("a verb failed")
    caused.__cause__ = made
    for raised in (made, caused, SandboxActsFailedError("acts failed", [made, ValueError("other")])):
        assert await expect_failure(_raise(raised), "a sleep", made) is raised


@pytest.mark.parametrize(
    ("raised", "caught"),
    [(None, "a sleep reported done"), (SandboxRefusedError("no"), "a sleep raised a refusal, not a failure")],
)
async def test_a_failed_act_reported_done_or_refused_is_caught(raised: SandboxError | None, caught: str) -> None:
    call = _done() if raised is None else _raise(raised)
    with pytest.raises(AssertionError, match=f"^{caught}"):
        await expect_failure(call, "a sleep", SandboxError("made"))


async def test_an_exec_that_exits_non_zero_is_caught() -> None:
    session = await with_permissive_policy(CommandFailingSandbox("true")).create_session(session_spec())
    with pytest.raises(AssertionError, match=r"^an exec after a wake failed: .*exit_code=1"):
        await expect_exec_works(session, "an exec after a wake")


async def test_another_failure_than_the_one_made_propagates() -> None:
    with pytest.raises(SandboxError, match=r"^another$"):
        await expect_failure(_raise(SandboxError("another")), "a sleep", SandboxError("made"))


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


async def test_the_ledger_is_on_the_given_client_for_the_block_and_on_the_one_before_after(
    ledger_redis: fakeredis.FakeAsyncRedis,
) -> None:
    store = LedgerStore(settings=SandboxSettings)
    given = fakeredis.FakeAsyncRedis(decode_responses=True)
    with ledger_on(given):
        async with store.client() as redis:
            assert redis is given
    async with store.client() as redis:
        assert redis is ledger_redis


def test_a_tar_holds_each_entry_as_given() -> None:
    stream = tar_of(
        ("dir", "d", None),
        ("file", "d/f", b"body"),
        ("sym", "s", "d/f"),
        ("hard", "h", "d/f"),
        ("fifo", "p", None),
        ("chr", "c", None),
    )

    with tarfile.open(fileobj=io.BytesIO(stream)) as archive:
        members = {member.name: member for member in archive.getmembers()}
        body = archive.extractfile("d/f")
        assert body is not None
        assert body.read() == b"body"
    assert members["d"].isdir()
    assert (members["s"].issym(), members["s"].linkname) == (True, "d/f")
    assert (members["h"].islnk(), members["h"].linkname) == (True, "d/f")
    assert members["p"].isfifo()
    assert members["c"].ischr()


@pytest.mark.parametrize(
    ("entry", "error"),
    [
        (("file", "f", "text"), TypeError),
        (("dir", "d", b"body"), TypeError),
        (("sym", "s", None), TypeError),
        (("fifo", "p", b"body"), TypeError),
        (("chr", "c", "1:3"), TypeError),
        (("sparse", "x", None), ValueError),
    ],
)
def test_a_tar_entry_whose_value_does_not_fit_its_kind_is_refused(
    entry: tuple[str, str, bytes | str | None], error: type[Exception]
) -> None:
    with pytest.raises(error, match=repr(entry[1])):
        tar_of(entry)
