"""The ``sandbox_exec`` base tool end to end: it runs IN the sandbox, it is loud on a
provider-less door, its per-tool ``input_schema`` preset delivery validates the caller,
and its ``fenced`` tier — enforced generically at the tool-run chokepoint — is a no-op
only where the platform does not fence.

``sandbox_exec`` acquires a session through the same kit chokepoint every consumer does,
runs ``argv`` in it, and returns the :class:`ExecResult`. A DELIVERY names concrete tools
as PRESETS over it (an authored ``input_schema`` becomes the exposed tool's input contract,
routed into the base tool's ``payload_arg``). Backend-invariant, so ``backendless``.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.manifests import build_sandbox_stack
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.backendless

# A digest-pinned image reference — inert under the fake provider (the host is the execution
# environment) but the model requires a digest, never a bare tag.
_IMAGE = "img@sha256:" + "0" * 64

# The home each session names, absent from the host: the fake gives the session a directory of its own.
_HOME = "/home/agent"

# A caller input contract for an ``input_schema`` preset: one required string, no extras.
_INPUT_SCHEMA = {
    "type": "object",
    "properties": {"msg": {"type": "string"}},
    "required": ["msg"],
    "additionalProperties": False,
}


def _sandbox_exec_no_provider(res, variants):
    """``build_sandbox_stack`` with the provider slot REMOVED — ``sandbox_exec`` binds but
    ``require_sandbox`` finds no provider, so the base tool fails loud."""
    config = build_sandbox_stack(res, variants)
    del config.manifest["sandbox_module"]
    return config


# ---- it runs in the sandbox ----------------------------------------------


@pytest.mark.needs("setting:tai42_e2e_fixtures.sandbox_provider", "setting:tool:sandbox_exec")
async def test_sandbox_exec_runs_argv_in_a_session(sandbox_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    token = uniq("exec")
    async with sandbox_stack.mcp() as mcp:
        result = await mcp.call_tool(
            "sandbox_exec", {"argv": ["python", "-c", f"print({token!r})"], "image": _IMAGE, "home_path": _HOME}
        )
    assert result.data.exit_code == 0, result.data
    assert token in result.data.stdout, result.data


@pytest.mark.needs("probe-tools", "setting:tai42_e2e_fixtures.sandbox_provider", "setting:tool:sandbox_exec")
async def test_two_persistent_calls_on_one_workspace_key_share_its_workspace(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = uniq("shared")
    token = uniq("kept")
    persistent = {"image": _IMAGE, "home_path": _HOME, "workspace_key": key, "durability": "persistent"}
    async with sandbox_stack.mcp() as mcp:
        first = await mcp.call_tool("sandbox_exec", {"argv": ["sh", "-c", f"printf {token} > kept.txt"], **persistent})
        assert first.data.exit_code == 0, first.data
        second = await mcp.call_tool("sandbox_exec", {"argv": ["cat", "kept.txt"], **persistent})
        assert (second.data.exit_code, second.data.stdout) == (0, token), second.data
        # Each call's destroy kept the disk; the key is rowless and its disk goes with remove_workspace.
        await mcp.call_tool("e2e_sandbox_probe", {"op": "remove_workspace", "workspace_key": key})


@pytest.mark.needs("process", "setting:tool:sandbox_exec", "setting:sandbox_module=unset")
async def test_sandbox_exec_is_loud_without_a_provider(fresh_stack) -> None:
    stack: TaiStack = fresh_stack(_sandbox_exec_no_provider)
    async with stack.mcp() as mcp:
        result = await mcp.call_tool(
            "sandbox_exec",
            {"argv": ["python", "-c", "pass"], "image": _IMAGE, "home_path": _HOME},
            raise_on_error=False,
        )
    assert result.is_error, result
    text = " ".join(getattr(part, "text", "") for part in result.content)
    assert "no sandbox provider is registered" in text, text


# ---- typed per-tool input schema -----------------------------------------


@pytest.mark.needs("kind:versioning", "setting:tai42_e2e_fixtures.sandbox_provider", "setting:tool:sandbox_exec")
async def test_input_schema_preset_validates_the_caller_and_routes_payload(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sandbox_stack.api()
    name = uniq("echo_stdin")
    # Author a preset over sandbox_exec whose input_schema is the exposed tool's contract; the
    # baked argv echoes the JSON payload (delivered on stdin) back out.
    created = await api.request_raw(
        "POST",
        "/api/presets",
        json={
            "name": name,
            "base_tool": "sandbox_exec",
            "description": "echo the validated payload",
            "fixed_kwargs": {
                "argv": ["python", "-c", "import sys; sys.stdout.write(sys.stdin.read())"],
                "image": _IMAGE,
                "home_path": _HOME,
            },
            "input_schema": _INPUT_SCHEMA,
        },
    )
    assert created.status_code == 200, created.text

    async with sandbox_stack.mcp() as mcp:
        # A valid caller object is validated and routed into the base tool's payload_arg.
        marker = uniq("payload")
        valid = await mcp.call_tool(name, {"msg": marker})
        assert marker in valid.data.stdout, valid.data

        # An object violating the schema (wrong type / forbidden extra) is rejected LOUDLY as a
        # caller error — never routed raw into the base tool.
        bad_type = await mcp.call_tool(name, {"msg": 123}, raise_on_error=False)
        assert bad_type.is_error, bad_type
        extra = await mcp.call_tool(name, {"msg": "x", "unexpected": 1}, raise_on_error=False)
        assert extra.is_error, extra


@pytest.mark.needs(
    "kind:versioning",
    "mutable",
    "setting:tai42_e2e_fixtures.sandbox_provider",
    "setting:tool:sandbox_exec",
    "setting:extension:prometheus_metrics",
)
async def test_an_extension_branch_of_an_input_schema_preset_presents_the_schema_and_runs_the_preset(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sandbox_stack.api()
    name = uniq("echo_branch")
    body = {
        "name": name,
        "base_tool": "sandbox_exec",
        "description": "echo the validated payload",
        "fixed_kwargs": {
            "argv": ["python", "-c", "import sys; sys.stdout.write(sys.stdin.read())"],
            "image": _IMAGE,
            "home_path": _HOME,
        },
        "input_schema": _INPUT_SCHEMA,
        "extensions": [["prometheus_metrics"]],
    }
    created = await api.request_raw("POST", "/api/presets", json=body)
    assert created.status_code == 200, created.text

    branch = f"{name}_prometheus_metrics"
    marker = uniq("payload")
    async with sandbox_stack.mcp() as mcp:
        listed = {tool.name: tool for tool in await mcp.list_tools()}
        schema = listed[branch].inputSchema
        assert "msg" in schema["properties"], schema
        assert schema["required"] == ["msg"], schema
        assert schema["additionalProperties"] is False, schema

        result = await mcp.call_tool(branch, {"msg": marker})
    assert marker in result.data.stdout, result.data

    open_schema = {key: value for key, value in _INPUT_SCHEMA.items() if key != "additionalProperties"}
    refused = await api.request_raw(
        "POST", "/api/presets", json={**body, "name": uniq("open_branch"), "input_schema": open_schema}
    )
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"] == (
        "input_schema cannot be presented to the preset's extensions: "
        'the schema must set "additionalProperties": false'
    ), refused.text


@pytest.mark.needs("probe-tools")
async def test_input_schema_over_an_unsupported_base_is_a_loud_authoring_error(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    # Declaring an input_schema over a base tool that registered NO PresetInputSchemaSupport
    # (``e2e_echo``) is refused loudly at the authoring chokepoint — the mechanism never
    # silently ignores a schema.
    resp = await sandbox_stack.api().request_raw(
        "POST",
        "/api/presets",
        json={
            "name": uniq("unsupported"),
            "base_tool": "e2e_echo",
            "description": "echo takes no input_schema",
            "input_schema": _INPUT_SCHEMA,
        },
    )
    assert resp.status_code == 400, resp.text
    assert "does not accept a preset input_schema" in resp.json()["error"], resp.text


# ---- the admin fence bites only where the platform fences ----------------


@pytest.mark.needs(
    "setting:tai42_e2e_fixtures.sandbox_provider",
    "setting:tool:sandbox_exec",
    "setting:ACCESS_CONTROL_ENABLE=false",
)
async def test_invocation_fence_is_a_no_op_with_access_control_off(
    sandbox_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    # With access control OFF, ``resolve_caller`` returns an admin, so the run-time tier
    # fence (generic, at the tool-run chokepoint) is a no-op: a bare ``sandbox_exec`` edge
    # call SUCCEEDS, proving the fence bites only where the platform fences at all.
    token = uniq("fence")
    async with sandbox_stack.mcp() as mcp:
        result = await mcp.call_tool(
            "sandbox_exec", {"argv": ["python", "-c", f"print({token!r})"], "image": _IMAGE, "home_path": _HOME}
        )
    assert result.data.exit_code == 0, result.data
    assert token in result.data.stdout, result.data
