"""The runner-selection seam of the process-based fake sandbox: which host process an exec's argv spawns.

The ``claude_code`` adapter always drives ``exec_start(["python", "-m", "tai_runner"], ...)``, so
the adapter code under test stays byte-identical to production. That argv is routed by the
``SANDBOX_FAKE_RUNNER`` env var — ``stub:<script>`` runs the scripted
:mod:`tai42_e2e_fixtures.claude_runner_stub` (the pure JSONL emulator, no vendor import), while
UNSET / ``real`` runs the actual materialized ``tai_runner`` payload under this interpreter (the
real-SDK smoke leg). A bare ``python`` / ``python3`` argv runs under this interpreter, so the
child is the SUT venv's Python, never a PATH-resolved one; every other argv spawns as given.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from pathlib import Path

from tai42_contract.sandbox import SandboxError

# The runner-selection env var. ``stub:<script>`` routes ``tai_runner`` to the scripted
# emulator with ``<script>`` named in the child env; UNSET or ``real`` runs the actual
# materialized payload under this interpreter.
_RUNNER_ENV = "SANDBOX_FAKE_RUNNER"

# The env var the scripted stub reads its script name off.
_RUNNER_SCRIPT_ENV = "SANDBOX_FAKE_RUNNER_SCRIPT"

# The env var the scripted stub reads the pinned SDK version off (resolved here from the plugin
# pin at spawn time — the stub itself imports nothing vendor).
_SDK_VERSION_ENV = "CLAUDE_AGENT_SDK_VERSION"

# The argv the ``claude_code`` adapter always drives its in-session runner with.
_RUNNER_ARGV = ["python", "-m", "tai_runner"]

# The scripted stub script beside this module.
_STUB_PATH = str(Path(__file__).with_name("claude_runner_stub.py"))


def _runner_launch() -> tuple[list[str], dict[str, str]]:
    """The ``tai_runner`` invocation ``SANDBOX_FAKE_RUNNER`` selects, and the extra env its child needs."""
    selector = os.environ.get(_RUNNER_ENV)
    if selector is None or selector == "real":
        return [sys.executable, "-m", "tai_runner"], {}
    if not selector.startswith("stub:"):
        raise SandboxError(
            f"{_RUNNER_ENV}={selector!r} is not a valid runner selector (expected 'real' or 'stub:<script>')"
        )
    script = selector[len("stub:") :]
    if not script:
        raise SandboxError(f"{_RUNNER_ENV}={selector!r} names no stub script after 'stub:'")
    # Imported only on a stack whose claude_code plugin is installed.
    from tai42_agents.claude_code.protocol import CLAUDE_AGENT_SDK_VERSION

    extra = {_RUNNER_SCRIPT_ENV: script, _SDK_VERSION_ENV: CLAUDE_AGENT_SDK_VERSION}
    return [sys.executable, _STUB_PATH], extra


def resolve_launch(argv: Sequence[str]) -> tuple[list[str], dict[str, str]]:
    """The host argv to spawn for ``argv``, and the extra env its child needs."""
    cmd = list(argv)
    if cmd == _RUNNER_ARGV:
        return _runner_launch()
    if cmd and cmd[0] in {"python", "python3"}:
        return [sys.executable, *cmd[1:]], {}
    return cmd, {}
