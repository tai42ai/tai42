"""The spec facts the kit hands a provider and the facets it refuses for a provider that does not offer them.

The key and the image are read off a policy-resolved spec once, for every provider; a spec naming
a prepared environment is refused at the create chokepoint, before the provider's primitive runs,
where the provider prepares no environment.
"""

from __future__ import annotations

import pytest
from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentRef,
    SandboxError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)

from tai42_kit.sandbox import image_of, workspace_key_of
from tai42_kit.sandbox.conformance_harness import with_permissive_policy

from .fakes import FakeSandbox, VerbLackingSandbox, session_spec

_HOME = "/home/user"
_UNPREPARED = PreparedEnvironmentRef(cache_key="sha256:abc", ref="prepared:abc")


# -- the key and the image of a policy-resolved spec --------------------------------------------


def test_the_key_of_a_spec_the_kit_resolved_is_its_workspace_key() -> None:
    assert workspace_key_of(session_spec(workspace_key="ws-1")) == "ws-1"


def test_a_spec_reaching_a_provider_with_no_workspace_key_is_a_wiring_fault() -> None:
    with pytest.raises(
        SandboxError, match=r"^a policy-resolved sandbox spec reached the provider with no workspace_key$"
    ):
        workspace_key_of(session_spec(workspace_key=None))


def test_the_image_of_a_spec_naming_one_is_its_image() -> None:
    assert image_of(session_spec(image="img:1")) == "img:1"


def test_a_spec_reaching_a_provider_with_no_image_is_a_wiring_fault() -> None:
    spec = SandboxSessionSpec(
        prepared_environment=_UNPREPARED, workspace_key="ws", durability="ephemeral", ttl_seconds=300
    )
    with pytest.raises(SandboxError, match=r"^a sandbox spec reached the provider with no image$"):
        image_of(spec)


# -- prepared_environment ----------------------------------------------------------------------


async def test_a_provider_preparing_no_environment_creates_a_spec_naming_its_image() -> None:
    sandbox = with_permissive_policy(VerbLackingSandbox())
    await sandbox.create_session(session_spec(image="img:1"))
    assert sandbox.created_specs[-1].image == "img:1"


async def test_a_provider_preparing_environments_creates_a_spec_naming_one() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    ref = await sandbox.prepare_environment(PreparedEnvironment(image="img:1", home_path=_HOME))
    await sandbox.create_session(
        SandboxSessionSpec(prepared_environment=ref, workspace_key="w", durability="ephemeral", ttl_seconds=300)
    )
    assert sandbox.created_specs[-1].prepared_environment == ref


async def test_the_prepared_environment_refusal_reads_the_spec_s_prepared_environment_field() -> None:
    # Past the contract's one-of-two validator, a spec carries an image too: the field alone decides.
    spec = session_spec(image="img:1", workspace_key="both").model_copy(update={"prepared_environment": _UNPREPARED})
    sandbox = with_permissive_policy(VerbLackingSandbox())
    with pytest.raises(SandboxSpecRejectedError, match=r"^provider cannot honor prepared_environment: "):
        await sandbox.create_session(spec)
    assert sandbox.created_specs == []
