"""The exception chain an outbound MCP failure is read across, and the status read from it."""

from __future__ import annotations

from tai42_skeleton.connectors.runtime.http_status import exception_chain, mcp_http_status


class _UnauthorizedError(Exception):
    status_code = 401


class _ServerError(Exception):
    status_code = 500


def test_a_groups_members_come_before_what_lies_behind_the_group():
    member = _UnauthorizedError()
    group = ExceptionGroup("close", [member])
    behind = _ServerError()
    group.__context__ = behind

    assert exception_chain(group) == [group, member, behind]
    assert mcp_http_status(group) == 401
