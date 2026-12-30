"""A person's command sandboxes: one key per person and profile, found and ended with their disks."""

from __future__ import annotations

import logging
import re

import pytest
from tai42_contract.sandbox import SandboxSession, SandboxSessionSpec, SandboxUnavailableError

from tai42_skeleton.connectors.command_server import person_sessions
from tai42_skeleton.connectors.command_server.person_sessions import command_session_ids, end_command_sessions
from tai42_skeleton.connectors.command_server.session_identity import command_session_labels, command_workspace_key

from .conftest import CommandSandbox


async def _session(sandbox: CommandSandbox, key: str, labels: dict[str, str]) -> SandboxSession:
    spec = SandboxSessionSpec(
        image="mcp@sha256:" + "a" * 64,
        workspace_key=key,
        durability="persistent",
        home_path="/home/sandbox",
        ttl_seconds=1800,
        labels=labels,
    )
    return await sandbox.create_session(spec)


async def _command_session(sandbox: CommandSandbox, person: str, profile: str) -> SandboxSession:
    return await _session(sandbox, command_workspace_key(person, profile), command_session_labels(person, profile))


def test_a_key_is_the_person_s_and_the_profile_s_alone() -> None:
    key = command_workspace_key("alice", "default")
    assert re.fullmatch(r"connectors-[0-9a-f]{16}", key)
    assert key == command_workspace_key("alice", "default")
    others = {command_workspace_key(*pair) for pair in [("alice", "small"), ("bob", "default"), ("alicedefault", "")]}
    assert key not in others
    assert len(others) == 3


async def test_the_end_destroys_each_of_the_person_s_with_its_disks_and_no_other(
    provider: CommandSandbox, caplog: pytest.LogCaptureFixture
) -> None:
    awake = await _command_session(provider, "alice", "default")
    asleep = await _command_session(provider, "alice", "small")
    await provider.sleep_session(asleep.id)
    kept = await _command_session(provider, "bob", "default")
    # A session some other consumer labelled with the person, on a key of its own.
    other = await _session(provider, "scratch", command_session_labels("alice", "default"))

    assert set(await command_session_ids("alice")) == {awake.id, asleep.id}
    with caplog.at_level(logging.INFO, logger=person_sessions.__name__):
        await end_command_sessions("alice", cause="the account was removed")

    assert await command_session_ids("alice") == []
    assert {info.id for info in await provider.list_sessions()} == {kept.id, other.id}
    assert set(provider.disks) == set(provider.homes) == {command_workspace_key("bob", "default"), "scratch"}
    ended = [record.getMessage() for record in caplog.records if "the account was removed" in record.getMessage()]
    assert len(ended) == 2
    assert all(any(session.id in line for line in ended) for session in (awake, asleep))


async def test_a_person_with_none_has_nothing_to_end(provider: CommandSandbox) -> None:
    await _command_session(provider, "bob", "default")
    assert await command_session_ids("alice") == []
    await end_command_sessions("alice", cause="the account was removed")
    assert len(await provider.list_sessions()) == 1


@pytest.mark.usefixtures("no_provider")
async def test_a_deployment_with_no_provider_has_none_and_ends_none() -> None:
    assert await command_session_ids("alice") == []
    with pytest.raises(SandboxUnavailableError):
        await end_command_sessions("alice", cause="the account was removed")
