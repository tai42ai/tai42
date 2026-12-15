#!/usr/bin/env python3
"""Run the e2e tests that drive the real Claude Code engine, for the credentials this run holds.

The credential of the harness's ``claude_agent`` seam runs the legs that call Anthropic, that of
``claude_gateway`` the leg that goes through a gateway, each read from the variable the harness
reads it from. Each absent key is a warning naming the legs that did not run; with
neither, nothing runs, the warnings say no real leg ran, and the exit code is 0. Only a key's
presence is read here.

The legs on the docker provider need the published engine image by digest, so where the
Anthropic key is present the reference in ``TAI_E2E_CLAUDE_BASE_IMAGE_REF`` is resolved to
the digest it names now.

Otherwise the exit code is pytest's.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from tai42_e2e.settings import REAL_SERVICES

E2E_DIR = Path(__file__).resolve().parents[1] / "e2e"
IMAGE_REF_VARIABLE = "TAI_E2E_CLAUDE_BASE_IMAGE_REF"

# The registry lookup's bound: a hung one fails loudly instead of stalling the caller.
_RESOLVE_TIMEOUT_S = 60

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


@dataclass(frozen=True)
class Seam:
    """One ``TAI_E2E_REAL`` seam of the legs, and the warning where its credential alone is absent."""

    name: str
    absent_warning: str

    @property
    def key_variable(self) -> str:
        """The variable the harness reads the seam's credential from."""
        (variable,) = REAL_SERVICES[self.name].required_env
        return variable


ANTHROPIC = Seam(
    name="claude_agent",
    absent_warning=(
        "the Claude Code real legs on the Anthropic key did not run: this run sees no "
        "TAI_E2E_CLAUDE_CODE_CREDENTIAL secret (the platform's Anthropic API key)"
    ),
)
GATEWAY = Seam(
    name="claude_gateway",
    absent_warning=(
        "the Claude Code gateway leg did not run: this run sees no TAI_E2E_CLAUDE_CODE_GATEWAY_CREDENTIAL secret "
        "(the platform's OpenRouter key)"
    ),
)
SEAMS = (ANTHROPIC, GATEWAY)

#: The warning, beside the gateway's, of a run that holds neither credential and so runs no leg.
NO_LEG_RAN = (
    "the Claude Code real legs did not run: this run sees no TAI_E2E_CLAUDE_CODE_CREDENTIAL secret "
    "(the platform's Anthropic API key)"
)

# No ``-x``: one leg's failure leaves the others to run. The files are named because
# collecting the whole suite imports sets that need their own setup.
PYTEST_COMMAND = [
    "uv",
    "run",
    "--no-sync",
    "pytest",
    "-q",
    "--timeout=120",
    "--basetemp=stacks-tmp",
    "-o",
    "log_cli=true",
    "--junitxml=junit-claude-code-real.xml",
    "-m",
    "claude_code_real",
    "tests/agents_claude/test_claude_agent_real_smoke.py",
    "tests/sandbox_local/test_claude_agent_local.py",
    "tests/sessions/test_session_claude_code_skill.py",
]


def _repository(reference: str) -> str:
    """``reference`` without its tag or digest; a colon before the last ``/`` is a registry's port."""
    name = reference.partition("@")[0]
    directory, slash, last = name.rpartition("/")
    return f"{directory}{slash}{last.partition(':')[0]}"


def resolve_image(reference: str) -> str:
    """The image ``reference`` names now, as ``<repository>@sha256:<digest>``."""
    command = ["docker", "buildx", "imagetools", "inspect", reference, "--format", "{{json .Manifest.Digest}}"]
    failure = f"::error::cannot resolve the image {reference!r} to a digest"
    try:
        result = subprocess.run(  # noqa: S603 fixed argv; the reference is the caller's own setting
            command, capture_output=True, text=True, check=False, timeout=_RESOLVE_TIMEOUT_S
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SystemExit(f"{failure}: {error}") from None
    if result.returncode != 0:
        raise SystemExit(f"{failure}: {result.stderr.strip()}")
    try:
        digest = json.loads(result.stdout)
    except ValueError:
        digest = None
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise SystemExit(f"{failure}: the registry lookup printed {result.stdout!r}")
    return f"{_repository(reference)}@{digest}"


def legs_environment(environ: Mapping[str, str], seams: list[Seam]) -> dict[str, str]:
    """``environ`` with the settings that turn on ``seams``' legs."""
    env = {**environ, "TAI_E2E_REAL": ",".join(seam.name for seam in seams)}
    if ANTHROPIC in seams:
        reference = environ.get(IMAGE_REF_VARIABLE)
        if not reference:
            raise SystemExit(f"::error::{IMAGE_REF_VARIABLE} is not set: it names the published engine image to run on")
        env["TAI_E2E_CLAUDE_BASE_IMAGE"] = resolve_image(reference)
    return env


def absent_warnings(present: list[Seam]) -> list[str]:
    """The warnings of a run that holds the credentials of ``present``: one per absent credential."""
    if not present:
        return [NO_LEG_RAN, GATEWAY.absent_warning]
    return [seam.absent_warning for seam in SEAMS if seam not in present]


def main() -> int:
    """Warn for each absent credential, then run the legs of those present."""
    present = [seam for seam in SEAMS if os.environ.get(seam.key_variable)]
    for warning in absent_warnings(present):
        print(f"::warning::{warning}", flush=True)
    if not present:
        return 0
    env = legs_environment(os.environ, present)
    return subprocess.run(PYTEST_COMMAND, cwd=E2E_DIR, env=env, check=False).returncode  # noqa: S603 fixed argv


if __name__ == "__main__":
    sys.exit(main())
