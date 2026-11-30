"""The people, keys and runs the runs-index scope cases are made of.

A person is an editor-role account signed in through the accounts provider — acting as itself,
its runs account-bound — with keys minted from below by its own session: each key acts as the
person, restricted to its own slice. A run is one dispatch of ``e2e_usage_probe``, which reports a
fixed usage and answers the runs-index row it ran in. Named ``_runs_scope_support`` so its basename
never collides with another suite's helper module.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from tai42_e2e import wait_for_async
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_owned, provision_owner
from tai42_e2e.stack import TaiStack

#: The probe every run here dispatches, and the usage it reports.
USAGE_PROBE = "e2e_usage_probe"
USAGE = {"input_tokens": 7, "output_tokens": 3}

#: The answer of a trace route to a caller who reads no row naming the trace.
TRACE_REFUSAL = "trace {} is not yours or does not exist"


@dataclass(frozen=True)
class Key:
    """A key minted by its person's session: ``key_id`` its own id, ``api`` a client acting as it."""

    key_id: str
    token: str
    api: ApiClient


@dataclass(frozen=True)
class Person:
    """An account ``principal`` with its signed-in session and the keys it minted."""

    principal: str
    session: str
    account: ApiClient
    keys: tuple[Key, ...]


def root_api(stack: TaiStack) -> ApiClient:
    """The seeded root key's client."""
    return stack.api(port=stack.port_a)


async def provision_person(stack: TaiStack, uniq: Callable[[str], str], *, keys: int = 0) -> Person:
    """A fresh signed-in account holding ``keys`` keys it minted itself."""
    root = root_api(stack)
    principal, session = await provision_owner(stack, root, uniq)
    account = root.with_token(session)
    minted: list[Key] = []
    for _ in range(keys):
        key_id, token = await mint_owned(account, uniq)
        minted.append(Key(key_id=key_id, token=token, api=root.with_token(token)))
    return Person(principal=principal, session=session, account=account, keys=tuple(minted))


async def run_tool(api: ApiClient, tool: str = USAGE_PROBE, arguments: dict[str, Any] | None = None) -> str:
    """Dispatch ``tool`` through ``POST /api/run-tool``; answer the run id its result names."""
    answer = await api.post(
        "/api/run-tool", json={"tool_name": tool, "arguments": USAGE if arguments is None else arguments}
    )
    assert answer["kind"] == "result", answer
    return answer["result"]["run"]


async def submit_tool(api: ApiClient, tool: str = USAGE_PROBE, arguments: dict[str, Any] | None = None) -> str:
    """Submit ``tool`` for background execution; answer the run id its result names once it succeeded."""
    submitted = await api.post(
        "/api/tool-runs", json={"tool_name": tool, "arguments": USAGE if arguments is None else arguments}, expect=202
    )
    run_id = submitted["run_id"]

    async def finished() -> dict[str, Any] | None:
        view = await api.get(f"/api/tool-runs/{run_id}")
        assert view["status"] != "failed", view
        return view if view["status"] == "succeeded" else None

    view = await wait_for_async(finished, deadline=30.0, message=f"background run {run_id!r} never succeeded")
    return view["result"]["run"]


async def listed(api: ApiClient, **query: str | int) -> list[dict[str, Any]]:
    """The runs-index rows ``api``'s caller lists under ``query``, one page of up to 200."""
    return (await api.get(f"/api/runs?{urlencode({'pageSize': 200, **query})}"))["items"]


async def row_of(api: ApiClient, run_id: str) -> dict[str, Any]:
    """The whole row ``run_id`` names as ``api``'s caller lists it, once the list serves it."""

    async def served() -> dict[str, Any] | None:
        rows = [row for row in await listed(api) if row.get("runId") == run_id]
        return rows[0] if rows else None

    return await wait_for_async(served, deadline=30.0, message=f"the runs index never listed run {run_id!r}")


def assert_recorded(row: dict[str, Any], *, door: str, principal: str, key: str | None) -> None:
    """``row`` is a successful one-attempt ``tool`` run under ``door``, bound as ``principal`` and ``key``, its usage
    the probe's."""
    assert (row["kind"], row["door"], row["outcome"]) == ("tool", door, "success"), row
    assert (row["principal"], row["key"]) == (principal, key), row
    assert row["attempts"] == [{"attempt": 1, "outcome": "success"}], row
    assert (row["inputTokens"], row["outputTokens"], row["costUsd"]) == (
        USAGE["input_tokens"],
        USAGE["output_tokens"],
        None,
    ), row


def run_ids(rows: list[dict[str, Any]]) -> set[str]:
    """The ids of the rows read whole among ``rows``."""
    return {row["runId"] for row in rows if "runId" in row}


async def create_shared_preset(owner: ApiClient, name: str, share_with: list[str] | str) -> None:
    """Save ``name`` over the usage probe as ``owner`` and share it with ``share_with``."""
    await owner.post(
        "/api/presets",
        json={"name": name, "base_tool": USAGE_PROBE, "description": "a shared probe", "fixed_kwargs": USAGE},
    )
    await owner.post(f"/api/presets/{name}/share", json={"with": share_with})
