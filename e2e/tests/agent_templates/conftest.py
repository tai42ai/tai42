"""The template family's set's own stacks: access control on, the agents family mounted, the fake kinds installed;
the same with one installed skill its manifest lists by hand; and the sessions stack whose ``api_tools`` curation
excludes one face."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tai42_e2e import Infra
from tai42_e2e.booting import boot_stack
from tai42_e2e.manifests import (
    build_agent_templates_stack,
    build_hand_listed_skill_stack,
    build_sessions_curated_faces_stack,
)
from tai42_e2e.stack import TaiStack


@pytest.fixture(scope="module")
def agent_templates_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from boot_stack(
        infra, tmp_path_factory.mktemp("agent-templates"), build_agent_templates_stack, seed_auth=True
    )


@pytest.fixture(scope="module")
def hand_listed_skill_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from boot_stack(
        infra, tmp_path_factory.mktemp("hand-listed-skill"), build_hand_listed_skill_stack, seed_auth=True
    )


@pytest.fixture(scope="module")
def curated_faces_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from boot_stack(
        infra, tmp_path_factory.mktemp("sessions-curated-faces"), build_sessions_curated_faces_stack, seed_auth=True
    )
