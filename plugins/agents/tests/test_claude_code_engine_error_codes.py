"""The index of the kind's error codes."""

from __future__ import annotations

from tai42_agents.claude_code.engine.error_codes import ErrorCode


def test_the_index_names_every_code() -> None:
    assert {code.value for code in ErrorCode} == {
        "engine_start_failed",
        "engine_version_mismatch",
        "resume_failed",
        "engine_server_failed",
        "plugin_load_failed",
        "login_failed",
        "remote_control_refused",
        "home_write_failed",
        "engine_protocol",
        "relay_killed",
        "turn_timeout",
        "turn_bound",
        "engine_result_error",
        "describe_failed",
        "engine_turn_refused",
        "credential_unresolved",
        "held_name_gone",
        "rewind_refused",
        "transcript_redaction_failed",
        "credential_removal_failed",
    }
