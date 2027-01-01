"""Finds code written twice, in Python and in TypeScript, over the whole tree.

A key names a file and, as a digest, the text in it that jscpd reports it shares with another copy: the longest run
of equal code it finds between the two, import lines included, which may reach past the copied block into equal code
beside it. The digest reads each run of white space as one space, so a re-indent changes nothing. An edit that changes
what the two places share, in the text or beside it, can change or add a key in both files; a comment inside one
TypeScript copy changes the key of that file alone. A copy added or removed also changes the keys of the files jscpd
then pairs anew.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any

from _whole_repo_checks.allow_list import Violation
from _whole_repo_checks.check import Check
from _whole_repo_checks.node_tools import run_node_tool
from _whole_repo_checks.shipped import BUNDLES
from check_file_size import is_generated, tracked_python_files

# Most shorter blocks are a test's set-up or a function's signature, which repeat without being copied.
MIN_TOKENS = 100
# A few long lines, such as the rows of a table in a docstring, reach the token count with no code in them.
MIN_LINES = 5


def _generated_python(root: Path) -> list[str]:
    # A generated module repeats what its generator writes, and no one edits it.
    return [
        path.relative_to(root).as_posix()
        for path in tracked_python_files(root)
        if is_generated(path.read_text(encoding="utf-8").splitlines()[:1])
    ]


def _violation(root: Path, side: dict[str, Any]) -> Violation:
    # Each side is read for itself: two copies may differ in a TypeScript comment. A position counts bytes.
    source = (root / side["name"]).read_bytes()
    text = source[side["startLoc"]["position"] : side["endLoc"]["position"]].decode()
    digest = hashlib.sha256(" ".join(text.split()).encode()).hexdigest()[:12]
    # The text may start inside a line, whose end alone would not tell a reader where the block is.
    opening = source.split(b"\n")[side["start"] - 1].decode().strip()
    return Violation(
        f"clone {digest}: {side['name']}",
        f"{side['name']}:{side['start']}",
        f"{side['end'] - side['start'] + 1} lines, from `{opening}`",
    )


def find_duplicate_code(root: Path) -> list[Violation]:
    """Each place of every block of at least ``MIN_TOKENS`` tokens and ``MIN_LINES`` lines that stands in several.

    Files git ignores, built bundles and generated modules are left out. Raises
    :class:`~_whole_repo_checks.node_tools.NodeToolError` when the scan reads no file.
    """
    with tempfile.TemporaryDirectory() as reports:
        run_node_tool(
            "jscpd",
            ".",
            f"--min-tokens={MIN_TOKENS}",
            f"--min-lines={MIN_LINES}",
            "--max-size=100mb",
            "--format=python,typescript,tsx",
            # JavaScript is read as TypeScript, so a copy between any two of the languages is found with its types.
            "--formats-exts=typescript:ts,mts,cts,js,mjs,cjs;tsx:tsx,jsx",
            "--cross-formats=typescript,tsx",
            f"--ignore={','.join([f'{BUNDLES}/**/*.js', *_generated_python(root)])}",
            "--fail-on-empty",
            "--reporters=json",
            f"--output={reports}",
            cwd=root,
        )
        report = json.loads(Path(reports, "jscpd-report.json").read_text(encoding="utf-8"))
    # One copy may stand in several clones.
    found = {
        _violation(root, side) for clone in report["duplicates"] for side in (clone["firstFile"], clone["secondFile"])
    }
    return sorted(found, key=lambda violation: (violation.key, violation.place))


CHECK = Check(
    "duplicate-code",
    find_duplicate_code,
    "Write the block once and use it in both places. Where both copies must stand, allow the key "
    "of each with the reason. An edit inside an allowed copy gives it a new key: correct its line.",
)
