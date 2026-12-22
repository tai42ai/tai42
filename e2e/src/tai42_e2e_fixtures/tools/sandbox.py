"""The sandbox lifecycle probe: drives every sandbox verb and read through the ONE acquisition
chokepoint, a later step addressing the session a ``create`` returned by its id. Registers at
import via ``@tai42_app.tools.tool``."""

from __future__ import annotations

import os

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentPackages,
    PreparedEnvironmentRef,
    Sandbox,
    SandboxSession,
    SandboxSessionInfo,
    SandboxSessionSpec,
)
from tai42_kit.sandbox import ManagedSandbox
from tai42_kit.sandbox.conformance_ledger import end_listed_objects

from tai42_e2e_fixtures.tools.basic import _push_marker

# The default digest-pinned image reference the probe requests (inert under the fake/local
# providers, but the model demands a digest, never a bare tag).
_PROBE_IMAGE = "img@sha256:" + "0" * 64

# The home every session and environment the probe asks for names unless the caller names another.
_PROBE_HOME = "/home/agent"


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_sandbox_probe(
    op: str,
    *,
    session_id: str | None = None,
    workspace_key: str = "e2e-probe",
    durability: str = "ephemeral",
    network: str = "egress",
    image: str = _PROBE_IMAGE,
    base_image: str | None = None,
    packages: dict[str, list[str]] | None = None,
    home_path: str = _PROBE_HOME,
    prepared_environment: dict[str, str] | None = None,
    argv: list[str] | None = None,
    path: str | None = None,
    data: str | None = None,
    ttl_seconds: int | None = 300,
    timeout_seconds: float = 30,
    remove_workspace: bool = True,
    record_key: str | None = None,
) -> dict:
    """Drive one sandbox lifecycle step through the ONE acquisition chokepoint.

    Acquires the provider via ``tai42_app.sandboxes.require_sandbox()`` (so a provider-less
    stack surfaces the typed loud ``SandboxUnavailableError`` through this tool's OWN
    error path — never a 501 route) and performs ``op``: on the provider ``create`` (with
    ``image`` or ``prepared_environment``, the ``{"cache_key"}`` a ``prepare`` returned) /
    ``prepare`` (an environment of ``image``, or of ``base_image`` and its ``packages`` in its place, whose home
    is ``home_path``) / ``list`` / ``reap`` /
    ``recover`` / ``sleep`` / ``remove_workspace`` / ``end_compute`` (the compute of the session
    ``session_id`` ended behind the ledger's back, its row left ``running``, through the
    conformance suite's seam); on the session ``session_id`` names ``exec`` /
    ``put`` / ``get`` / ``list_dir`` / ``touch`` / ``info`` / ``destroy`` (its disks kept with
    ``remove_workspace`` false). The outcome is returned
    AND, when ``record_key`` is set, RPUSHed onto ``e2e:rec:{record_key}`` so a spec reads it
    back through ``stack.records``.
    """
    sandbox = tai42_app.sandboxes.require_sandbox()

    if op == "create":
        outcome = await _create(
            sandbox,
            workspace_key=workspace_key,
            durability=durability,
            network=network,
            image=image,
            home_path=home_path,
            prepared_environment=prepared_environment,
            ttl_seconds=ttl_seconds,
        )
    elif op == "prepare":
        environment = PreparedEnvironment(
            image=None if base_image is not None else image,
            base_image=base_image,
            packages=PreparedEnvironmentPackages.model_validate(packages or {}),
            home_path=home_path,
        )
        ref = await sandbox.prepare_environment(environment)
        outcome = {"cache_key": ref.cache_key}
    elif op == "list":
        infos = await sandbox.list_sessions()
        outcome = {"sessions": [info.id for info in infos]}
    elif op == "reap":
        outcome = {"reaped": await sandbox.reap()}
    elif op == "recover":
        outcome = {"acts": await sandbox.recover_orphans()}
    elif op == "sleep":
        await sandbox.sleep_session(_require(session_id, "session_id"))
        outcome = {"slept": True}
    elif op == "remove_workspace":
        await sandbox.remove_workspace(workspace_key)
        outcome = {"removed": workspace_key}
    elif op == "end_compute":
        if not isinstance(sandbox, ManagedSandbox):
            raise TypeError(
                f"the compute of a session is ended through the kit's base; {type(sandbox).__name__} is none"
            )
        ended = _require(session_id, "session_id")
        await end_listed_objects(sandbox, ended)
        outcome = {"ended": ended}
    else:
        session = await sandbox.get_session(_require(session_id, "session_id"))
        outcome = await _run_session_op(
            session,
            op,
            argv=argv,
            path=path,
            data=data,
            timeout_seconds=timeout_seconds,
            remove_workspace=remove_workspace,
        )

    if record_key is not None:
        await _push_marker(record_key, outcome)
    return {"op": op, "pid": os.getpid(), **outcome}


async def _create(
    sandbox: Sandbox,
    *,
    workspace_key: str,
    durability: str,
    network: str,
    image: str,
    home_path: str,
    prepared_environment: dict[str, str] | None,
    ttl_seconds: int | None,
) -> dict:
    """Create a session on ``image``, or on the prepared environment named in its place."""
    prepared = None if prepared_environment is None else PreparedEnvironmentRef.model_validate(prepared_environment)
    spec = SandboxSessionSpec(
        image=None if prepared is not None else image,
        prepared_environment=prepared,
        workspace_key=workspace_key,
        durability=durability,  # type: ignore[arg-type]  # validated by the model
        network=network,  # type: ignore[arg-type]  # validated by the model
        home_path=home_path,
        ttl_seconds=ttl_seconds,
    )
    session = await sandbox.create_session(spec)
    return {"session_id": session.id, "workspace_path": session.workspace_path}


async def _run_session_op(
    session: SandboxSession,
    op: str,
    *,
    argv: list[str] | None,
    path: str | None,
    data: str | None,
    timeout_seconds: float,
    remove_workspace: bool,
) -> dict:
    """Run one op against the session the chokepoint returned for its id, returning its outcome."""
    if op == "exec":
        result = await session.exec(argv or [], timeout_seconds=timeout_seconds)
        return {"exit_code": result.exit_code, "stdout": result.stdout, "stderr": result.stderr}
    if op == "put":
        await session.put_file(_require(path, "path"), (data or "").encode("utf-8"))
        return {"put": path}
    if op == "get":
        payload = await session.get_file(_require(path, "path"))
        return {"data": payload.decode("utf-8", "replace")}
    if op == "list_dir":
        entries = await session.list_dir(_require(path, "path"))
        return {"entries": [{"name": entry.name, "kind": entry.kind, "bytes": entry.bytes} for entry in entries]}
    if op == "touch":
        await session.touch()
        return {"touched": True}
    if op == "info":
        return _info_outcome(await session.info())
    if op == "destroy":
        await session.destroy(remove_workspace=remove_workspace)
        return {"destroyed": True}
    raise ValueError(f"unknown sandbox probe op {op!r}")


def _info_outcome(info: SandboxSessionInfo) -> dict:
    return {
        "session_id": info.id,
        "workspace_key": info.workspace_key,
        "workspace_path": info.workspace_path,
        "durability": info.durability,
        "state": info.state,
        "state_cause": info.state_cause,
        "state_detail": info.state_detail,
        "cpu": info.cpu.model_dump(),
        "memory": info.memory.model_dump(),
    }


def _require(value: str | None, name: str) -> str:
    if value is None:
        raise ValueError(f"this sandbox probe op requires {name!r}")
    return value
