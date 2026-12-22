"""What a sibling kill reported: its finding line, and a signalled kill's status line before it."""

from __future__ import annotations

import pytest
from tai42_contract.sandbox import SandboxError

from tai42_kit.sandbox.exec_group_scripts import KILL_NOTHING_RUNNING, KILL_NOTHING_RUNNING_OUTPUT_HELD, kill_finding
from tai42_kit.sandbox.exec_kill import KillOutcome, KillResult
from tai42_kit.sandbox.exec_status_scripts import kill_report


@pytest.mark.parametrize(
    ("line", "result"),
    [
        (b"signalled", KillResult(KillOutcome.SIGNALLED)),
        (b"signalled output-held", KillResult(KillOutcome.SIGNALLED, output_held=True)),
        (b"nothing-running", KillResult(KillOutcome.NOTHING_RUNNING)),
        (b"nothing-running output-held", KillResult(KillOutcome.NOTHING_RUNNING, output_held=True)),
        (b"signalled extra", None),
        (b"0", None),
        (b"", None),
    ],
)
def test_the_kill_finding_reads_the_kill_line(line: bytes, result: KillResult | None) -> None:
    assert kill_finding(line) == result


@pytest.mark.parametrize(
    ("stdout", "result"),
    [
        (b"137\nsignalled\n", KillResult(KillOutcome.SIGNALLED, exit_code=137)),
        (b"0\nsignalled output-held\n", KillResult(KillOutcome.SIGNALLED, exit_code=0, output_held=True)),
        (f"{KILL_NOTHING_RUNNING}\n".encode(), KillResult(KillOutcome.NOTHING_RUNNING)),
        (f"{KILL_NOTHING_RUNNING_OUTPUT_HELD}\n".encode(), KillResult(KillOutcome.NOTHING_RUNNING, output_held=True)),
    ],
)
def test_a_kill_report_gives_the_finding_with_the_signalled_argvs_status(stdout: bytes, result: KillResult) -> None:
    assert kill_report(stdout) == result


@pytest.mark.parametrize("stdout", [b"", b"stopped\n", b"0\nstopped\n"])
def test_a_kill_report_naming_no_finding_raises(stdout: bytes) -> None:
    with pytest.raises(SandboxError, match="unknown finding"):
        kill_report(stdout)


@pytest.mark.parametrize("stdout", [b"signalled\n", b"0\n1\nsignalled\n", b"x\nsignalled\n", b"\xff\nsignalled\n"])
def test_a_signalled_kill_report_with_no_single_status_line_raises(stdout: bytes) -> None:
    with pytest.raises(SandboxError, match="unreadable exit status"):
        kill_report(stdout)
