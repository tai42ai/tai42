#!/usr/bin/env python3
"""Run the checks only the whole repository shows; fail on every violation they find.

Every check asked for runs to its end, whatever an earlier one returned.
"""

from __future__ import annotations

import argparse
import sys
import traceback
from collections.abc import Sequence
from pathlib import Path

from _whole_repo_checks import dead_code, duplicate_code, duplicate_names, import_layers
from _whole_repo_checks.check import Check, run_check

CHECKS: tuple[Check, ...] = (duplicate_code.CHECK, duplicate_names.CHECK, import_layers.CHECK, dead_code.CHECK)


def main(argv: Sequence[str] | None = None, *, root: Path | None = None, checks: Sequence[Check] = CHECKS) -> int:
    """Run the named checks, or all of them; return 1 when one failed or could not run."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("names", nargs="*", metavar="check", help=f"one of: {', '.join(c.name for c in checks)}")
    args = parser.parse_args(argv)
    by_name = {check.name: check for check in checks}
    unknown = [name for name in args.names if name not in by_name]
    if unknown:
        parser.error(f"no such check: {', '.join(unknown)}")
    root = root or Path(__file__).resolve().parents[1]
    passed = True
    for check in [by_name[name] for name in args.names] or checks:
        try:
            passed = run_check(check, root) and passed
        except Exception:
            # One check that cannot run fails the whole run, and the others still report.
            traceback.print_exc()
            print(f"{check.name}: FAILED, it could not run")
            passed = False
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
