"""A prepared environment as the live engine holds it.

The environment is an image on the engine, tagged by its key and carrying the environment's
markers, which the provider's listing reads.

Docker-gated: the parent conftest keeps this module out of collection unless
``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from tai42_kit.sandbox import EnvironmentMarkers
from tai42_kit.sandbox.conformance_harness import free_environment_key

from ._support import CONFORMANCE_ENVIRONMENT_TEMPLATE, DockerSandbox, environment_tag, open_sandbox

pytestmark = [pytest.mark.needs("no-stack", "helper:docker-engine"), pytest.mark.timeout(600)]


@pytest.fixture
async def sandbox() -> AsyncIterator[DockerSandbox]:
    async with open_sandbox() as live:
        yield live


async def test_a_prepared_environment_is_an_image_tagged_by_its_key(sandbox: DockerSandbox) -> None:
    ref = await sandbox.prepare_environment(CONFORMANCE_ENVIRONMENT_TEMPLATE.definition)
    docker = await sandbox._engine.client()
    try:
        built = await docker.images.inspect(environment_tag(ref.cache_key))
        assert (
            EnvironmentMarkers(cache_key=ref.cache_key).as_text().items() <= (built["Config"]["Labels"] or {}).items()
        )
    finally:
        await free_environment_key(sandbox, CONFORMANCE_ENVIRONMENT_TEMPLATE.definition)
