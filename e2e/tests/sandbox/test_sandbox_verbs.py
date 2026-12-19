"""The sandbox verbs and reads driven THROUGH the running SUT via ``e2e_sandbox_probe``.

Sleep and the wake, ``remove_workspace``, ``list_dir``, the prepared environment and the home it
seeds, ``info``'s state with its cause and detail, the recovery, the refusals of the contract
and a session with no TTL — each through the ONE acquisition chokepoint on the process-based
fake provider, on the single-worker ``sandbox_stack``. Backend-invariant, so ``backendless``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.mcp import McpClient
from tai42_e2e.sandbox_probe_ops import sandbox_probe_on
from tai42_e2e.stack import TaiStack

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs(
        "probe-tools",
        "setting:tai42_e2e_fixtures.sandbox_provider",
        "topology:workers=1",
    ),
]

_IMAGE = "img@sha256:" + "0" * 64
_HOME = "/home/agent"

# The exec in flight across a recovery: it writes its start file, then waits for its go file and ends.
_STARTED_FILE = "in-flight.started"
_GO_FILE = "in-flight.go"
_IN_FLIGHT_ARGV = ("sh", "-c", f": > {_STARTED_FILE}; while [ ! -e {_GO_FILE} ]; do sleep 0.05; done; echo done")


async def _probe_error(mcp: McpClient, op: str, **kwargs: Any) -> str:
    """Drive one probe op the provider refuses, returning the error's text."""
    result = await mcp.call_tool("e2e_sandbox_probe", {"op": op, **kwargs}, raise_on_error=False)
    assert result.is_error, result
    return " ".join(getattr(part, "text", "") for part in result.content)


# ---- sleep and the wake ------------------------------------------------------


async def test_a_slept_session_keeps_its_disk_and_the_create_over_it_wakes_the_same_row(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = uniq("sleep")
    async with sandbox_stack.mcp() as mcp:
        created = await sandbox_probe_on(mcp, "create", workspace_key=key, durability="persistent")
        await sandbox_probe_on(mcp, "put", session_id=created["session_id"], path="kept.txt", data="kept")
        await sandbox_probe_on(mcp, "sleep", session_id=created["session_id"])
        await sandbox_probe_on(mcp, "sleep", session_id=created["session_id"])  # idempotent on an asleep row

        slept = await sandbox_probe_on(mcp, "info", session_id=created["session_id"])
        assert (slept["state"], slept["state_cause"], slept["state_detail"]) == ("asleep", "sleep", None), slept

        woken = await sandbox_probe_on(mcp, "create", workspace_key=key, durability="persistent", ttl_seconds=120)
        assert woken["session_id"] == created["session_id"], woken
        info = await sandbox_probe_on(mcp, "info", session_id=woken["session_id"])
        assert (info["state"], info["state_cause"], info["state_detail"]) == ("running", None, None), info
        got = await sandbox_probe_on(mcp, "get", session_id=woken["session_id"], path="kept.txt")
        assert got["data"] == "kept", got
        await sandbox_probe_on(mcp, "destroy", session_id=woken["session_id"])


async def test_an_ephemeral_create_over_an_asleep_key_is_refused(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = uniq("asleep")
    async with sandbox_stack.mcp() as mcp:
        created = await sandbox_probe_on(mcp, "create", workspace_key=key, durability="persistent")
        await sandbox_probe_on(mcp, "sleep", session_id=created["session_id"])
        refused = await _probe_error(mcp, "create", workspace_key=key, durability="ephemeral")
        assert f"workspace {key} has durable disks: a wake cannot change durability" in refused, refused
        woken = await sandbox_probe_on(mcp, "create", workspace_key=key, durability="persistent")
        await sandbox_probe_on(mcp, "destroy", session_id=woken["session_id"])


async def test_a_create_over_a_running_key_is_refused(sandbox_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    key = uniq("running")
    async with sandbox_stack.mcp() as mcp:
        created = await sandbox_probe_on(mcp, "create", workspace_key=key, durability="persistent")
        for durability in ("persistent", "ephemeral"):
            refused = await _probe_error(mcp, "create", workspace_key=key, durability=durability)
            assert f"a session is up on workspace {key}" in refused, refused
        await sandbox_probe_on(mcp, "destroy", session_id=created["session_id"])


# ---- remove_workspace ------------------------------------------------------------


async def test_remove_workspace_is_refused_while_a_row_holds_the_key_and_removes_the_kept_disks_after(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = uniq("remove")
    async with sandbox_stack.mcp() as mcp:
        created = await sandbox_probe_on(mcp, "create", workspace_key=key, durability="persistent")
        await sandbox_probe_on(mcp, "put", session_id=created["session_id"], path="gone.txt", data="gone")
        held = f"workspace {key} is held by session {created['session_id']}"
        refused = await _probe_error(mcp, "remove_workspace", workspace_key=key)
        assert held in refused, refused
        await sandbox_probe_on(mcp, "sleep", session_id=created["session_id"])
        refused = await _probe_error(mcp, "remove_workspace", workspace_key=key)
        assert held in refused, refused

        await sandbox_probe_on(mcp, "destroy", session_id=created["session_id"], remove_workspace=False)
        await sandbox_probe_on(mcp, "remove_workspace", workspace_key=key)
        await sandbox_probe_on(mcp, "remove_workspace", workspace_key=key)  # idempotent on a key with no disks

        fresh = await sandbox_probe_on(mcp, "create", workspace_key=key, durability="persistent")
        miss = await _probe_error(mcp, "get", session_id=fresh["session_id"], path="gone.txt")
        assert "not found" in miss, miss
        await sandbox_probe_on(mcp, "destroy", session_id=fresh["session_id"])


# ---- list_dir, the marker, the home ------------------------------------------------


async def test_list_dir_lists_a_workspace_directory(sandbox_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    async with sandbox_stack.mcp() as mcp:
        created = await sandbox_probe_on(mcp, "create", workspace_key=uniq("list"))
        await sandbox_probe_on(mcp, "put", session_id=created["session_id"], path="dir/a.txt", data="abc")
        listed = await sandbox_probe_on(mcp, "list_dir", session_id=created["session_id"], path="dir")
        assert listed["entries"] == [{"name": "a.txt", "kind": "file", "bytes": 3}], listed
        await sandbox_probe_on(mcp, "destroy", session_id=created["session_id"])


async def test_a_put_and_a_get_at_the_marker_s_path_are_refused_with_the_one_text(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    async with sandbox_stack.mcp() as mcp:
        created = await sandbox_probe_on(mcp, "create", workspace_key=uniq("marker"))
        for op, extra in (("put", {"data": "forged"}), ("get", {})):
            refused = await _probe_error(mcp, op, session_id=created["session_id"], path=".tai42-session", **extra)
            assert "path .tai42-session is the platform's" in refused, refused
        await sandbox_probe_on(mcp, "destroy", session_id=created["session_id"])


async def test_a_session_on_a_prepared_environment_finds_its_packages_on_path_and_its_home_is_a_second_disk(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    async with sandbox_stack.mcp() as mcp:
        definition = {"base_image": _IMAGE, "packages": {"pip": ["probe-pip-tool"], "npm": ["probe-npm-tool"]}}
        prepared = await sandbox_probe_on(mcp, "prepare", home_path=_HOME, **definition)
        again = await sandbox_probe_on(mcp, "prepare", home_path=_HOME, **definition)
        assert again == prepared, again

        created = await sandbox_probe_on(
            mcp,
            "create",
            workspace_key=uniq("home"),
            durability="persistent",
            home_path=_HOME,
            prepared_environment={"cache_key": prepared["cache_key"]},
        )
        session_id = created["session_id"]
        for command in ("probe-pip-tool", "probe-npm-tool"):
            found = await sandbox_probe_on(mcp, "exec", session_id=session_id, argv=[command])
            assert found["exit_code"] == 0, (command, found)
        # The home is no part of the workspace the file verbs serve.
        home = await sandbox_probe_on(mcp, "exec", session_id=session_id, argv=["sh", "-c", 'printf %s "$HOME"'])
        assert not PurePosixPath(home["stdout"]).is_relative_to(created["workspace_path"]), (home, created)
        await sandbox_probe_on(mcp, "destroy", session_id=session_id)


# ---- info, the readings and a session with no TTL ----------------------------------


async def test_info_reads_the_running_state_and_the_readings_a_host_process_gives(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = uniq("info")
    async with sandbox_stack.mcp() as mcp:
        created = await sandbox_probe_on(mcp, "create", workspace_key=key)
        info = await sandbox_probe_on(mcp, "info", session_id=created["session_id"])
        assert info["workspace_key"] == key, info
        assert (info["state"], info["state_cause"], info["state_detail"]) == ("running", None, None), info
        assert info["cpu"] == {"value": None, "reason": "a host process is uncapped"}, info
        assert info["memory"] == {"value": None, "reason": "a host process is uncapped"}, info
        await sandbox_probe_on(mcp, "destroy", session_id=created["session_id"])


async def test_a_session_with_no_ttl_is_not_reaped_and_refuses_a_touch(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    async with sandbox_stack.mcp() as mcp:
        created = await sandbox_probe_on(mcp, "create", workspace_key=uniq("no-ttl"), ttl_seconds=None)
        assert created["session_id"] not in (await sandbox_probe_on(mcp, "reap"))["reaped"]
        refused = await _probe_error(mcp, "touch", session_id=created["session_id"])
        assert "this session has no TTL" in refused, refused
        assert (await sandbox_probe_on(mcp, "info", session_id=created["session_id"]))["state"] == "running"
        await sandbox_probe_on(mcp, "destroy", session_id=created["session_id"])


# ---- the recovery ----------------------------------------------------------------


async def test_the_recovery_leaves_a_live_persistent_session_alone_with_an_exec_in_flight(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = uniq("live")
    async with sandbox_stack.mcp() as mcp, sandbox_stack.mcp() as exec_mcp:
        created = await sandbox_probe_on(mcp, "create", workspace_key=key, durability="persistent")
        session_id = created["session_id"]
        in_flight = asyncio.create_task(
            sandbox_probe_on(exec_mcp, "exec", session_id=session_id, argv=list(_IN_FLIGHT_ARGV), timeout_seconds=60)
        )
        try:

            async def started() -> bool:
                result = await mcp.call_tool(
                    "e2e_sandbox_probe",
                    {"op": "get", "session_id": session_id, "path": _STARTED_FILE},
                    raise_on_error=False,
                )
                return not result.is_error

            await wait_for_async(started, deadline=30.0, message="the exec meant to be in flight never started")
            acts = (await sandbox_probe_on(mcp, "recover"))["acts"]
            assert not any(session_id in act or key in act for act in acts), acts
            assert not in_flight.done(), "the exec in flight ended across the recovery"
            await sandbox_probe_on(mcp, "put", session_id=session_id, path=_GO_FILE, data="")
            finished = await in_flight
            assert (finished["exit_code"], finished["stdout"].strip()) == (0, "done"), finished
        finally:
            if not in_flight.done():
                in_flight.cancel()
        assert (await sandbox_probe_on(mcp, "info", session_id=session_id))["state"] == "running"
        after = await sandbox_probe_on(mcp, "exec", session_id=session_id, argv=["true"])
        assert after["exit_code"] == 0, after
        await sandbox_probe_on(mcp, "destroy", session_id=session_id)


async def test_the_recovery_sleeps_a_persistent_row_whose_compute_was_lost_writing_its_cause_and_finding(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = uniq("recovered")
    async with sandbox_stack.mcp() as mcp:
        created = await sandbox_probe_on(mcp, "create", workspace_key=key, durability="persistent")
        await sandbox_probe_on(mcp, "put", session_id=created["session_id"], path="kept.txt", data="kept")
        await sandbox_probe_on(mcp, "end_compute", session_id=created["session_id"])
        acts = (await sandbox_probe_on(mcp, "recover"))["acts"]
        assert any(created["session_id"] in act for act in acts), acts

        info = await sandbox_probe_on(mcp, "info", session_id=created["session_id"])
        assert (info["state"], info["state_cause"]) == ("asleep", "recovered"), info
        assert info["state_detail"] == (
            f"the provider lists no compute for the running row {created['session_id']} on workspace {key}"
        ), info
        woken = await sandbox_probe_on(mcp, "create", workspace_key=key, durability="persistent")
        got = await sandbox_probe_on(mcp, "get", session_id=woken["session_id"], path="kept.txt")
        assert got["data"] == "kept", got
        await sandbox_probe_on(mcp, "destroy", session_id=woken["session_id"])


async def test_the_recovery_removes_an_ephemeral_row_whose_compute_is_gone(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = uniq("lost")
    async with sandbox_stack.mcp() as mcp:
        created = await sandbox_probe_on(mcp, "create", workspace_key=key)
        await sandbox_probe_on(mcp, "end_compute", session_id=created["session_id"])
        acts = (await sandbox_probe_on(mcp, "recover"))["acts"]
        assert any(created["session_id"] in act and "removed it" in act for act in acts), acts
        gone = await _probe_error(mcp, "info", session_id=created["session_id"])
        assert "not found" in gone, gone
