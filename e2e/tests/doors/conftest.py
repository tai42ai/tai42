"""The door-registry set's own stacks.

``doors_stack`` mounts every router module over a backend with its scheduler, access control
off, with the stub channel registered; it serves the core's declarations and fires every door
whose deposit the set reads. ``plugin_doors_users_stack`` boots the accounts profile, seeded with
a root key, mounting the accounts plugin's ``routes_users`` alone beside the web channel plugin;
the profile mounting both of the accounts plugin's route modules is the suite's ``accounts_stack``.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tai42_e2e import Infra
from tai42_e2e.booting import boot_stack
from tai42_e2e.manifests import build_doors_stack, build_plugin_doors_users_stack
from tai42_e2e.stack import TaiStack


@pytest.fixture(scope="module")
def doors_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from boot_stack(infra, tmp_path_factory.mktemp("doors"), build_doors_stack)


@pytest.fixture(scope="module")
def plugin_doors_users_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from boot_stack(
        infra, tmp_path_factory.mktemp("plugin-doors-users"), build_plugin_doors_users_stack, seed_auth=True
    )
