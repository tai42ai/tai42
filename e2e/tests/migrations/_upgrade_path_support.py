"""Support for the deploy/upgrade-path leg: the distribution bundle and its two
migrate-before-serve surfaces, rendered without a live cluster.

A fresh deploy must never serve against a database with pending migrations. Two
runners encode that ordering, and this module renders each statically so the leg
can assert it:

  - the chart schema-init hook (``helm template``): a Job running ``tai db
    migrate``. On EXTERNAL Postgres it is a ``pre-install,pre-upgrade`` hook, so
    the schema lands before any serve/backend pod starts; on the QUICKSTART
    Postgres it is ``post-install,post-upgrade`` (the release DB cannot exist at
    pre-hook time) and the boot gate self-heals the window.
  - the compose bundle (``docker compose config``): a one-shot ``db-migrate``
    service running ``db migrate``, which serve and backend gate on via
    ``depends_on: {condition: service_completed_successfully}``.

The artifacts live in the ``tai-distribution`` checkout ``TAI_E2E_DISTRIBUTION_PATH``
names, and rendering needs ``helm`` / ``docker`` on PATH. A checkout without the chart,
or a missing CLI, fails the leg loudly. Wrong rendered content is a hard assertion
failure in the leg itself.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from tai42_e2e.settings import HarnessSettings

# The migrate command both surfaces run, and the compose completion condition
# serve/backend gate on. Named once so every assertion reads the same invariant.
MIGRATE_ARGS = ["db", "migrate"]
GATE_CONDITION = "service_completed_successfully"


#: The upgrade-path leg: in the run where ``TAI_E2E_DISTRIBUTION_PATH`` names the checkout.
UPGRADE_PATH_LEG = pytest.mark.opt_in(
    "distribution_path", reason="the upgrade-path leg renders the tai-distribution checkout's chart and compose bundle"
)


def distribution_root() -> Path:
    """The ``tai-distribution`` checkout ``TAI_E2E_DISTRIBUTION_PATH`` names; one without the
    chart dir raises."""
    configured = HarnessSettings().distribution_path
    if configured is None:
        raise RuntimeError(
            "TAI_E2E_DISTRIBUTION_PATH is unset; the upgrade-path leg needs the tai-distribution checkout"
        )
    root = Path(configured)
    if not (root / "charts" / "tai" / "Chart.yaml").is_file():
        raise RuntimeError(
            f"TAI_E2E_DISTRIBUTION_PATH names {root}, which holds no charts/tai/Chart.yaml: "
            "not a tai-distribution checkout"
        )
    return root


def require_cli(name: str, *, renders: str) -> None:
    """Raise when ``name`` is not on PATH — the leg renders ``renders`` with it and
    cannot fabricate the output."""
    if shutil.which(name) is None:
        raise RuntimeError(f"{name} is not on PATH; the upgrade-path leg renders the {renders} with it")


def _run(argv: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> str:
    """Run ``argv`` to completion, returning stdout; a non-zero exit raises loudly
    with both streams (a broken render is never swallowed into an empty parse)."""
    proc = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"{' '.join(argv)} failed (exit {proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
    return proc.stdout


def compose_config(root: Path, *, overlay: bool) -> dict[str, Any]:
    """The fully-resolved compose bundle as ``docker compose config`` renders it
    (JSON), base file alone or base + local build overlay.

    ``POSTGRES_PASSWORD`` is a required (defaulted-less) substitution in the
    bundle, so a throwaway value is supplied to let ``config`` resolve; the leg
    never inspects it. ``TAI_SIBLINGS`` points the overlay's build context at a
    real dir so ``config`` resolves the build stanza without a checkout layout."""
    compose_dir = root / "compose"
    argv = ["docker", "compose", "-f", "docker-compose.yml"]
    if overlay:
        argv += ["-f", "docker-compose.local.yml"]
    argv += ["config", "--format", "json"]
    env = {
        **os.environ,
        "POSTGRES_PASSWORD": "e2e-upgrade-path-render-only",
        "TAI_SIBLINGS": str(root.parent),
    }
    return json.loads(_run(argv, cwd=compose_dir, env=env))


def render_schema_init_job(chart_dir: Path, *, quickstart: bool) -> dict[str, Any]:
    """The rendered schema-init Job for one Postgres ownership shape.

    QUICKSTART (``postgresql.enabled=true``) owns its DB; EXTERNAL
    (``postgresql.enabled=false``) requires a pre-existing host + auth secret, set
    here to throwaway coordinates so the template resolves. ``schemaInit.enabled``
    is forced on so the hook renders regardless of which features are toggled —
    the leg is about the hook's command and phase, not the feature gate."""
    sets = ["--set", "schemaInit.enabled=true"]
    if quickstart:
        sets += ["--set", "postgresql.enabled=true"]
    else:
        sets += [
            "--set",
            "postgresql.enabled=false",
            "--set",
            "postgresql.host=e2e-external-pg.invalid",
            "--set",
            "postgresql.auth.existingSecret=e2e-external-db-secret",
        ]
    show = ["--show-only", "templates/schema-init-job.yaml"]
    argv = ["helm", "template", "e2e-upgrade-path", str(chart_dir), *sets, *show]
    rendered = _run(argv, cwd=chart_dir)
    doc = yaml.safe_load(rendered)
    if doc is None:
        raise RuntimeError(f"schema-init-job.yaml rendered empty for chart {chart_dir} (quickstart={quickstart})")
    return doc
