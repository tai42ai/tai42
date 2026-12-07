"""The provider the session suite runs on accepts the spec the session actor sends its compute."""

from __future__ import annotations

from tai42_contract.sandbox import SandboxPolicy, SandboxSessionSpec
from tai42_contract.sessions import AgentTemplate

from ._scripted_kind import ScriptedKind
from .conftest import PreparingSandbox

_DURABLE_POLICY = SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True)


async def test_the_actor_s_spec_with_a_prepared_environment_and_a_home_path_creates_a_session(
    ledger_redis: object,
) -> None:
    sandbox = PreparingSandbox()
    sandbox.bind_policy(_DURABLE_POLICY)
    template = AgentTemplate(name="assistant", version=1, kind="scripted", instructions="be brief")
    environment = ScriptedKind("scripted").environment(template)
    prepared = await sandbox.prepare_environment(environment)

    await sandbox.create_session(
        SandboxSessionSpec(
            prepared_environment=prepared,
            workspace_key="s-1",
            durability="persistent",
            home_path=environment.home_path,
            ttl_seconds=None,
        )
    )

    assert sandbox.created_keys == ["s-1"]
    assert sandbox.objects["s-1"].durability == "persistent"
