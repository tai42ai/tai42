"""The door-registry set's own stack.

``doors_stack`` and ``access_controlled_doors_stack``, which the ownership set shares, are the
suite's. ``plugin_doors_users_stack`` boots the accounts profile, seeded with
a root key, mounting the accounts plugin's ``routes_users`` alone beside the web channel plugin;
the profile mounting both of the accounts plugin's route modules is the suite's ``accounts_stack``.
``run_tool_uncovered_doors_stack`` is ``access_controlled_doors_stack`` with ``POST /api/run-tool`` left out of the
seeded catch-all, so a public pin is the one route id of the tools door.
"""

from __future__ import annotations

import functools
from collections.abc import Iterator

import pytest

from tai42_e2e import Infra
from tai42_e2e.booting import boot_seeded_stack, boot_stack
from tai42_e2e.manifests import build_access_controlled_doors_stack, build_plugin_doors_users_stack
from tai42_e2e.seeding import seed_bootstrap_key
from tai42_e2e.stack import TaiStack


@pytest.fixture(scope="module")
def plugin_doors_users_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from boot_stack(
        infra, tmp_path_factory.mktemp("plugin-doors-users"), build_plugin_doors_users_stack, seed_auth=True
    )


#: The tools door's run route, which ``run_tool_uncovered_doors_stack`` leaves out of its catch-all.
RUN_TOOL_ROUTE = "/api/run-tool"


@pytest.fixture(scope="module")
def run_tool_uncovered_doors_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    seed = functools.partial(seed_bootstrap_key, infra, uncovered=(RUN_TOOL_ROUTE,))
    with boot_seeded_stack(
        infra, tmp_path_factory.mktemp("run-tool-uncovered-doors"), build_access_controlled_doors_stack, seed
    ) as (stack, _):
        yield stack
