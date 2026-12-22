"""The deploy/upgrade path: every runner migrates before it serves.

A fresh deploy of the framework runs its pending migrations before any process
serves, so the boot gate (which refuses a database with pending migrations) never
fires in normal operation. Two runners encode that, and this leg asserts each from
its statically rendered artifact — no live cluster needed:

- *chart*: the schema-init hook Job runs ``tai db migrate``. On external Postgres
  it is a pre-install/pre-upgrade hook (schema lands before serve/backend pods); on
  the quickstart Postgres it is a post-install/post-upgrade hook.
- *compose*: the one-shot ``db-migrate`` service runs ``db migrate`` and serve +
  backend gate on its successful completion.

The artifacts live in the tai-distribution checkout ``TAI_E2E_DISTRIBUTION_PATH``
names and render through ``helm`` / ``docker compose``; without that setting the leg
is left out of the run, and a missing chart or CLI fails it.
"""

from __future__ import annotations

import pytest

from ._upgrade_path_support import (
    GATE_CONDITION,
    MIGRATE_ARGS,
    UPGRADE_PATH_LEG,
    compose_config,
    distribution_root,
    render_schema_init_job,
    require_cli,
)

pytestmark = [pytest.mark.needs("no-stack", "cli", "setting:tai-distribution-checkout"), UPGRADE_PATH_LEG]


def _schema_init_container(job: dict) -> dict:
    """The schema-init container of a rendered Job, by name — never positional, so
    an added sidecar can never silently shift which container is asserted."""
    containers = job["spec"]["template"]["spec"]["containers"]
    named = {c["name"]: c for c in containers}
    assert "schema-init" in named, f"no schema-init container in {sorted(named)}"
    return named["schema-init"]


@pytest.mark.parametrize(
    ("quickstart", "expected_hook"),
    [
        (False, "pre-install,pre-upgrade"),
        (True, "post-install,post-upgrade"),
    ],
    ids=["external-pg", "quickstart-pg"],
)
def test_chart_schema_init_hook_migrates_before_serve(quickstart: bool, expected_hook: str) -> None:
    require_cli("helm", renders="chart schema-init hook")
    root = distribution_root()

    job = render_schema_init_job(root / "charts" / "tai", quickstart=quickstart)

    assert job["kind"] == "Job"
    # The hook runs the migration chain.
    assert _schema_init_container(job)["args"] == MIGRATE_ARGS
    # The hook PHASE is what makes it migrate-before-serve: pre-hook on external
    # Postgres (schema before pods), post-hook on the release-owned quickstart DB.
    assert job["metadata"]["annotations"]["helm.sh/hook"] == expected_hook


def test_compose_bundle_migrates_before_serve() -> None:
    require_cli("docker", renders="compose bundle")
    root = distribution_root()

    services = compose_config(root, overlay=False)["services"]

    # The one-shot runs the migration chain and exits (never a long-lived service).
    db_migrate = services["db-migrate"]
    assert db_migrate["command"] == MIGRATE_ARGS
    assert db_migrate.get("restart") == "no"

    # Both serving processes refuse to start until the migrate one-shot exits 0 —
    # migrate-before-serve, encoded as a completion gate.
    for name in ("serve", "backend"):
        gate = services[name]["depends_on"]["db-migrate"]
        assert gate["condition"] == GATE_CONDITION, f"{name} does not gate on db-migrate completion"


def test_compose_local_overlay_keeps_migrate_service() -> None:
    # The local build overlay is keyed by service name; a rename that orphaned the
    # migrate service would drop its build override and its completion gate. Assert
    # the overlaid bundle still resolves with the gated one-shot intact.
    require_cli("docker", renders="compose bundle")
    root = distribution_root()

    services = compose_config(root, overlay=True)["services"]

    assert services["db-migrate"]["command"] == MIGRATE_ARGS
    assert "build" in services["db-migrate"], "local overlay lost the db-migrate build override"
    for name in ("serve", "backend"):
        assert services[name]["depends_on"]["db-migrate"]["condition"] == GATE_CONDITION
