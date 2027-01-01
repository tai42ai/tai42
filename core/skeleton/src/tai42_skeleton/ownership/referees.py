"""The referee lists the holder checks ask, each in a slot the app's build fills."""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.tools import TemplateDeleteReferee, ToolDeleteReferee

_automation_tool_referees: Sequence[ToolDeleteReferee] | None = None
_configuration_referees: Sequence[TemplateDeleteReferee] | None = None


def install_automation_tool_referees(value: Sequence[ToolDeleteReferee]) -> None:
    """Install the referees asked before a preset version drops extension branches."""
    global _automation_tool_referees
    _automation_tool_referees = value


def automation_tool_referees() -> Sequence[ToolDeleteReferee]:
    """The referees asked before a preset version drops extension branches.

    ``RuntimeError`` while none are installed.
    """
    if _automation_tool_referees is None:
        raise RuntimeError("the slot automation_tool_referees is read before the app's build installed it")
    return _automation_tool_referees


def install_configuration_referees(value: Sequence[TemplateDeleteReferee]) -> None:
    """Install the referees asked before a stored file shared with everyone is edited or no longer so shared."""
    global _configuration_referees
    _configuration_referees = value


def configuration_referees() -> Sequence[TemplateDeleteReferee]:
    """The referees asked before a stored file shared with everyone is edited or no longer so shared.

    ``RuntimeError`` while none are installed.
    """
    if _configuration_referees is None:
        raise RuntimeError("the slot configuration_referees is read before the app's build installed it")
    return _configuration_referees
