"""The ``sandbox_exec`` base tool: its load-time tool-mechanism declarations, its teardown, key and bound.

Imported here with the bound (unstarted) app so the module's load-time
``register_input_schema_support`` / ``register_tier`` calls land on the app's registries.
The run-time admin fence is generic — enforced at the tool-run chokepoint, not inside the
tool — so it is tested at that seam (``tests/tools/test_run_tier_fence.py``), never here.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from collections.abc import Iterator

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import SandboxError, SandboxPolicy, SandboxSpecRejectedError, SandboxUnavailableError
from tai42_contract.tools import FailureState, failure_state, failure_state_scope
from tai42_kit.sandbox.kit_session import KitSandboxSession

from tai42_skeleton.app.instance import build_app
from tai42_skeleton.tools.builtin import sandbox_exec as se

from ...sandbox.in_memory_provider import InMemorySandbox

_IMAGE = "img@sha256:" + "0" * 64
_HOME = "/home/user"


def test_declares_input_schema_support_and_fenced_tier_at_load() -> None:
    # Import-order-independent: the two per-base-tool registries are process-shared and
    # RESET on every app_context boot, so a prior test's boot may have wiped the module's
    # first-import declaration. Re-run the module's load against a clean, manifest-less app
    # (the tool decorator no-ops with no manifest; only the two declarations run) so the
    # assertion sees the module's OWN declared values regardless of suite ordering.
    app = build_app()
    with tai42_app.bound(app):
        app._manifest = None
        app._input_schema_support_registry.reset()
        app._registration_tier_registry.reset()
        sys.modules.pop("tai42_skeleton.tools.builtin.sandbox_exec", None)
        importlib.import_module("tai42_skeleton.tools.builtin.sandbox_exec")
        support = tai42_app.presets.input_schema_support("sandbox_exec")
        assert support is not None
        assert support.payload_arg == "payload"
        # The tier is declared through the tools facet and read back through both facet
        # names — the SAME shared registry.
        assert tai42_app.tools.tier("sandbox_exec") == "fenced"
        assert tai42_app.presets.registration_tier("sandbox_exec") == "fenced"


@pytest.mark.usefixtures("process_app_bound")
async def test_sandbox_exec_is_loud_without_a_provider() -> None:
    # The tool builds no policy of its own: with no provider registered on the bare app, the
    # acquisition chokepoint raises loudly rather than silently degrading. (The run-time
    # tier fence is a separate, generic concern at the tool-run seam.)
    with pytest.raises(SandboxUnavailableError):
        await se.sandbox_exec(["echo"], image=_IMAGE, home_path=_HOME)


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch, ledger_redis: object, open_reach: None) -> Iterator[InMemorySandbox]:
    sandbox = InMemorySandbox()
    sandbox.bind_policy(SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True))
    app = build_app()
    with tai42_app.bound(app):
        monkeypatch.setattr(app._sandbox_holder, "_sandbox", sandbox)
        yield sandbox


async def test_the_teardown_keeps_the_disks_so_a_second_persistent_call_finds_the_first_s_file(
    provider: InMemorySandbox,
) -> None:
    await se.sandbox_exec(
        ["write", "note", "kept"], image=_IMAGE, home_path=_HOME, workspace_key="shared", durability="persistent"
    )
    result = await se.sandbox_exec(
        ["read", "note"], image=_IMAGE, home_path=_HOME, workspace_key="shared", durability="persistent"
    )
    assert result.stdout == "kept"
    assert (provider.destroyed, provider.removed) == (["shared", "shared"], [])
    assert await provider.list_sessions() == []


async def test_two_calls_naming_no_key_get_two_sessions(provider: InMemorySandbox) -> None:
    await asyncio.gather(
        se.sandbox_exec(["cat"], image=_IMAGE, home_path=_HOME), se.sandbox_exec(["cat"], image=_IMAGE, home_path=_HOME)
    )
    assert len(provider.created_keys) == 2
    assert len(set(provider.created_keys)) == 2


async def test_a_persistent_call_naming_no_key_is_refused_naming_the_field(provider: InMemorySandbox) -> None:
    with pytest.raises(SandboxSpecRejectedError, match="workspace_key"):
        await se.sandbox_exec(["cat"], image=_IMAGE, home_path=_HOME, durability="persistent")
    assert provider.created_keys == []


async def test_a_home_path_that_is_no_home_is_refused_naming_the_field(provider: InMemorySandbox) -> None:
    with pytest.raises(SandboxSpecRejectedError, match="home_path"):
        await se.sandbox_exec(["cat"], image=_IMAGE, home_path="relative")
    assert provider.created_keys == []


async def test_the_home_the_call_names_is_the_session_s(provider: InMemorySandbox) -> None:
    await se.sandbox_exec(["cat"], image=_IMAGE, home_path="/home/other")
    (runtime,) = provider.sessions.values()
    assert runtime.home_path == "/home/other"


async def test_output_past_the_bound_is_the_tool_s_error(provider: InMemorySandbox, monkeypatch) -> None:
    monkeypatch.setenv("TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES", "8")
    with pytest.raises(SandboxError, match="exec output bound: 24 bytes dropped"):
        await se.sandbox_exec(["loud", "32"], image=_IMAGE, home_path=_HOME)
    assert provider.destroyed == provider.created_keys
    assert provider.removed == []


async def _broken(*_args: object, **_kwargs: object) -> None:
    raise SandboxUnavailableError("the sandbox is gone")


async def test_a_session_that_could_not_be_created_never_reached_the_command(
    provider: InMemorySandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(provider, "create_session", _broken)
    with failure_state_scope():
        with pytest.raises(SandboxUnavailableError):
            await se.sandbox_exec(["cat"], image=_IMAGE, home_path=_HOME)
        assert failure_state() is FailureState.NEVER_REACHED


async def test_a_sandbox_that_died_in_the_command_leaves_it_not_known_whether_it_ran(
    provider: InMemorySandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(KitSandboxSession, "exec", _broken)
    with failure_state_scope():
        with pytest.raises(SandboxUnavailableError):
            await se.sandbox_exec(["cat"], image=_IMAGE, home_path=_HOME)
        assert failure_state() is FailureState.NOT_KNOWN
