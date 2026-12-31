"""The committed description of the platform's latest database structure, ``structure.sql``, and its check.

It is the schema of the harness's template database as the Postgres server's own ``pg_dump`` prints it, run in the
server's container. ``python -m tai42_e2e.structure`` writes it.
"""

from __future__ import annotations

import difflib
import subprocess
from pathlib import Path

from tai42_e2e.pg import _TEMPLATE_DB, PostgresAdmin
from tai42_e2e.settings import HarnessSettings

STRUCTURE_FILE = Path(__file__).resolve().parents[2] / "structure.sql"

_REGENERATE = "cd e2e && uv run --no-sync python -m tai42_e2e.structure"

# The lines of a dump that name the server or the run, not the schema. ``\restrict`` carries a random key.
_UNSTABLE_LINES = ("SET ", "SELECT pg_catalog.set_config", "--", "\\restrict", "\\unrestrict")


def dump_structure(harness: HarnessSettings) -> str:
    """The template database's schema, less the lines that name the server or the run."""
    argv = ["docker", "exec", harness.pg_container, "pg_dump", f"--username={harness.pg_user}"]
    argv += ["--schema-only", "--no-owner", "--no-privileges", "--no-comments", _TEMPLATE_DB]
    unavailable = (
        f"cannot run pg_dump in the container {harness.pg_container!r}: TAI_E2E_PG_CONTAINER names the container "
        "of the Postgres server at TAI_E2E_PG_HOST"
    )
    try:
        dump = subprocess.run(argv, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise RuntimeError(f"{unavailable} ({exc})") from exc
    if dump.returncode != 0:
        raise RuntimeError(f"{unavailable} (exit {dump.returncode}): {dump.stderr}")
    kept = [line for line in dump.stdout.splitlines() if not line.startswith(_UNSTABLE_LINES)]
    return "\n".join(kept).strip("\n") + "\n"


def check_structure(harness: HarnessSettings) -> None:
    """Raise with the diff and the regenerating command where the template's schema is not the committed one."""
    diff = "\n".join(
        difflib.unified_diff(
            STRUCTURE_FILE.read_text(encoding="utf-8").splitlines(),
            dump_structure(harness).splitlines(),
            fromfile="e2e/structure.sql",
            tofile="the schema the migration chains make",
            lineterm="",
        )
    )
    if diff:
        raise AssertionError(
            "e2e/structure.sql is not the schema the migration chains make; "
            f"regenerate it with `{_REGENERATE}`:\n{diff}"
        )


def main() -> None:
    """Build the template database from the chains and write its structure to the committed file."""
    harness = HarnessSettings()
    PostgresAdmin(harness).ensure_template()
    STRUCTURE_FILE.write_text(dump_structure(harness), encoding="utf-8")


if __name__ == "__main__":
    main()
