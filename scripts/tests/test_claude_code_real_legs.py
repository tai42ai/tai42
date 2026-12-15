"""Tests for scripts/claude_code_real_legs.py — which real legs run for which credentials.

``subprocess.run`` is replaced throughout, so no registry, vendor or stack is reached, and
every credential is a made-up value.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from tai42_e2e.settings import RealService

import claude_code_real_legs as legs  # importable via the pytest pythonpath setting

REFERENCE = "registry.example/acme/engine:latest"
DIGEST = "sha256:" + "a" * 64
ANTHROPIC_VALUE = "made-up-anthropic-value"
GATEWAY_VALUE = "made-up-gateway-value"

NO_LEG_RAN_WARNING = (
    "::warning::the Claude Code real legs did not run: this run sees no TAI_E2E_CLAUDE_CODE_CREDENTIAL secret "
    "(the platform's Anthropic API key)\n"
)
ANTHROPIC_LEGS_WARNING = (
    "::warning::the Claude Code real legs on the Anthropic key did not run: this run sees no "
    "TAI_E2E_CLAUDE_CODE_CREDENTIAL secret (the platform's Anthropic API key)\n"
)
GATEWAY_WARNING = (
    "::warning::the Claude Code gateway leg did not run: this run sees no "
    "TAI_E2E_CLAUDE_CODE_GATEWAY_CREDENTIAL secret (the platform's OpenRouter key)\n"
)


@dataclass
class Commands:
    """Stands in for ``subprocess.run``: answers the registry lookup and the pytest run."""

    lookup: subprocess.CompletedProcess[str] | Exception = field(
        default_factory=lambda: subprocess.CompletedProcess([], 0, stdout=f'"{DIGEST}"', stderr="")
    )
    pytest_code: int = 0
    lookups: list[list[str]] = field(default_factory=list)
    pytest_runs: list[tuple[list[str], dict[str, Any]]] = field(default_factory=list)

    def run(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] == "docker":
            self.lookups.append(argv)
            if isinstance(self.lookup, Exception):
                raise self.lookup
            return self.lookup
        self.pytest_runs.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, self.pytest_code)


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> Commands:
    stand_in = Commands()
    monkeypatch.setattr(legs.subprocess, "run", stand_in.run)
    for variable in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "TAI_E2E_REAL", "TAI_E2E_CLAUDE_BASE_IMAGE"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("TAI_E2E_CLAUDE_BASE_IMAGE_REF", REFERENCE)
    return stand_in


@pytest.mark.parametrize("absent", [None, ""])
def test_with_neither_credential_nothing_runs_and_both_warnings_are_written(
    commands: Commands, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], absent: str | None
) -> None:
    if absent is not None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", absent)
        monkeypatch.setenv("OPENROUTER_API_KEY", absent)
    assert legs.main() == 0
    assert capsys.readouterr().out == NO_LEG_RAN_WARNING + GATEWAY_WARNING
    assert commands.lookups == []
    assert commands.pytest_runs == []


def test_the_anthropic_credential_alone_runs_its_legs_on_the_resolved_image(
    commands: Commands, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANTHROPIC_VALUE)
    assert legs.main() == 0
    assert capsys.readouterr().out == GATEWAY_WARNING
    [(_, kwargs)] = commands.pytest_runs
    assert kwargs["env"]["TAI_E2E_REAL"] == "claude_agent"
    assert kwargs["env"]["TAI_E2E_CLAUDE_BASE_IMAGE"] == f"registry.example/acme/engine@{DIGEST}"
    assert kwargs["env"]["ANTHROPIC_API_KEY"] == ANTHROPIC_VALUE


def test_the_gateway_credential_alone_runs_its_leg_and_resolves_no_image(
    commands: Commands, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", GATEWAY_VALUE)
    monkeypatch.delenv("TAI_E2E_CLAUDE_BASE_IMAGE_REF")
    assert legs.main() == 0
    assert capsys.readouterr().out == ANTHROPIC_LEGS_WARNING
    [(_, kwargs)] = commands.pytest_runs
    assert kwargs["env"]["TAI_E2E_REAL"] == "claude_gateway"
    assert "TAI_E2E_CLAUDE_BASE_IMAGE" not in kwargs["env"]
    assert commands.lookups == []


def test_both_credentials_run_every_leg_with_no_warning_and_no_value_printed(
    commands: Commands, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANTHROPIC_VALUE)
    monkeypatch.setenv("OPENROUTER_API_KEY", GATEWAY_VALUE)
    assert legs.main() == 0
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")
    [(argv, kwargs)] = commands.pytest_runs
    assert kwargs["env"]["TAI_E2E_REAL"] == "claude_agent,claude_gateway"
    assert kwargs["cwd"] == Path(__file__).resolve().parents[2] / "e2e"
    assert argv == [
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


def test_a_credential_is_read_from_the_variable_the_harness_names(
    commands: Commands, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(legs.REAL_SERVICES, "claude_gateway", RealService(required_env=("RENAMED_KEY",), inbound=False))
    monkeypatch.setenv("RENAMED_KEY", GATEWAY_VALUE)
    assert legs.main() == 0
    assert capsys.readouterr().out == ANTHROPIC_LEGS_WARNING
    [(_, kwargs)] = commands.pytest_runs
    assert kwargs["env"]["TAI_E2E_REAL"] == "claude_gateway"


def test_the_exit_code_is_pytests(commands: Commands, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", GATEWAY_VALUE)
    commands.pytest_code = 5
    assert legs.main() == 5


def test_an_unset_image_reference_fails_before_any_leg(commands: Commands, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANTHROPIC_VALUE)
    monkeypatch.delenv("TAI_E2E_CLAUDE_BASE_IMAGE_REF")
    with pytest.raises(SystemExit) as raised:
        legs.main()
    assert raised.value.code == (
        "::error::TAI_E2E_CLAUDE_BASE_IMAGE_REF is not set: it names the published engine image to run on"
    )
    assert commands.pytest_runs == []


@pytest.mark.parametrize(
    ("reference", "repository"),
    [
        ("registry.example/acme/engine:latest", "registry.example/acme/engine"),
        ("registry.example/acme/engine", "registry.example/acme/engine"),
        ("localhost:5000/engine:1.2", "localhost:5000/engine"),
        ("localhost:5000/engine", "localhost:5000/engine"),
        ("engine:latest", "engine"),
        (f"registry.example/acme/engine:1.2@sha256:{'b' * 64}", "registry.example/acme/engine"),
    ],
)
def test_a_reference_resolves_to_its_repository_at_the_digest(
    commands: Commands, reference: str, repository: str
) -> None:
    assert legs.resolve_image(reference) == f"{repository}@{DIGEST}"
    assert commands.lookups == [
        ["docker", "buildx", "imagetools", "inspect", reference, "--format", "{{json .Manifest.Digest}}"]
    ]


@pytest.mark.parametrize(
    ("lookup", "cause"),
    [
        (subprocess.CompletedProcess([], 1, stdout="", stderr="ERROR: not found\n"), "ERROR: not found"),
        (subprocess.CompletedProcess([], 0, stdout="", stderr=""), "the registry lookup printed ''"),
        (subprocess.CompletedProcess([], 0, stdout="null", stderr=""), "the registry lookup printed 'null'"),
        (
            subprocess.CompletedProcess([], 0, stdout='"sha256:abc"', stderr=""),
            "the registry lookup printed '\"sha256:abc\"'",
        ),
        (FileNotFoundError(2, "No such file or directory", "docker"), "[Errno 2] No such file or directory: 'docker'"),
        (subprocess.TimeoutExpired(["docker"], 60), "Command '['docker']' timed out after 60 seconds"),
    ],
)
def test_a_failed_resolution_names_the_reference_and_runs_no_leg(
    commands: Commands,
    monkeypatch: pytest.MonkeyPatch,
    lookup: subprocess.CompletedProcess[str] | Exception,
    cause: str,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANTHROPIC_VALUE)
    commands.lookup = lookup
    with pytest.raises(SystemExit) as raised:
        legs.main()
    assert raised.value.code == f"::error::cannot resolve the image '{REFERENCE}' to a digest: {cause}"
    assert commands.pytest_runs == []
