"""The per-person settings set's own stack: the accounts profile, the limits doors, the neutral accounts providers."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tai42_e2e import Infra
from tai42_e2e.booting import boot_stack
from tai42_e2e.manifests import build_limits_stack
from tai42_e2e.stack import TaiStack


@pytest.fixture(scope="module")
def limits_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from boot_stack(infra, tmp_path_factory.mktemp("limits"), build_limits_stack, seed_auth=True)
