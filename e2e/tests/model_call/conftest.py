"""The model-call set's stacks: the model-call profile on the redis checkpoint store, on the memory one, on the
redis one with a context overflow that summarizes, and on the redis one with a short redelivery horizon and its pause
index behind a relay a test severs.

Each is seeded with a root key and holds the principals its neutral provider lists, created through the principals
door before any case runs; its model is the session's scripted stub.

The checkpoint Redis has one usable logical database, and each redis stack holds it until its module ends: a module
uses at most one of them.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable, Iterator

import pytest

from tai42_e2e import Infra, StackResources
from tai42_e2e.booting import boot_seeded_stack, connector_keys
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.manifests import (
    build_model_call_bounds_stack,
    build_model_call_memory_stack,
    build_model_call_stack,
    build_model_call_summary_stack,
)
from tai42_e2e.manifests.ownership import OWNERSHIP_MEMBERS
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.principals import ensure_members_principals
from tai42_e2e.seeding import seed_bootstrap_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tcprelay import TcpRelay, wait_relay_ready
from tai42_e2e.topology import StackConfig
from tai42_e2e.variants import Variants


def _boot(
    infra: Infra,
    root: str,
    tmp_path_factory: pytest.TempPathFactory,
    builder: Callable[[StackResources, Variants], StackConfig],
    llm_stub: LlmStub,
    oauth_idp: OAuthIdp,
    *,
    allocate_checkpoint_db: bool,
) -> Iterator[TaiStack]:
    resource_kwargs = {"llm_base_url": llm_stub.base_url, "idp_base_url": oauth_idp.base_url, **connector_keys()}
    with boot_seeded_stack(
        infra,
        tmp_path_factory.mktemp(root),
        builder,
        functools.partial(seed_bootstrap_key, infra),
        resource_kwargs=resource_kwargs,
        allocate_checkpoint_db=allocate_checkpoint_db,
    ) as (stack, _):
        asyncio.run(ensure_members_principals(stack.api(), OWNERSHIP_MEMBERS))
        yield stack


@pytest.fixture(scope="module")
def model_call_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub, oauth_idp: OAuthIdp
) -> Iterator[TaiStack]:
    yield from _boot(
        infra, "model-call", tmp_path_factory, build_model_call_stack, llm_stub, oauth_idp, allocate_checkpoint_db=True
    )


@pytest.fixture(scope="module")
def model_call_memory_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub, oauth_idp: OAuthIdp
) -> Iterator[TaiStack]:
    yield from _boot(
        infra,
        "model-call-memory",
        tmp_path_factory,
        build_model_call_memory_stack,
        llm_stub,
        oauth_idp,
        allocate_checkpoint_db=False,
    )


@pytest.fixture(scope="module")
def model_call_summary_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub, oauth_idp: OAuthIdp
) -> Iterator[TaiStack]:
    yield from _boot(
        infra,
        "model-call-summary",
        tmp_path_factory,
        build_model_call_summary_stack,
        llm_stub,
        oauth_idp,
        allocate_checkpoint_db=True,
    )


@pytest.fixture(scope="module")
def model_call_bounds_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub, oauth_idp: OAuthIdp
) -> Iterator[tuple[TaiStack, TcpRelay]]:
    redis_host, redis_port = infra.settings.redis_host_port
    with TcpRelay(redis_host, redis_port) as relay:
        wait_relay_ready(relay)
        for stack in _boot(
            infra,
            "model-call-bounds",
            tmp_path_factory,
            functools.partial(build_model_call_bounds_stack, relay=relay),
            llm_stub,
            oauth_idp,
            allocate_checkpoint_db=True,
        ):
            yield stack, relay
