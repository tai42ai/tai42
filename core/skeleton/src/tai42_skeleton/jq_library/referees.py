"""The jq library referee registry, the body behind ``app.storage.register_jq_library_referee``.

A referee is called with every file a library write names (id under the place -> text, or ``None`` for a file
left out; a file named with its stored text included), while the library that write would produce is pinned as the
current library, and answers one line per stored jq program its owner holds that the jq compile check
refuses against it; it changes nothing. :meth:`JqLibraryRefereeRegistry.reports` is the gather the checked write reads.
Reset on every ``start()``: the platform's referees re-register from their startup and reload handlers and a
plugin's from its module import. A second registration of one referee raises.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TypeGuard

from tai42_contract.tools import JqLibraryReferee

from tai42_skeleton.template.referee_answers import referee_name


def _is_report(answer: object) -> TypeGuard[list[str] | tuple[str, ...]]:
    return isinstance(answer, list | tuple) and all(isinstance(line, str) for line in answer)


class JqLibraryRefereeRegistry:
    """The registry of jq library referees of one serving epoch."""

    def __init__(self) -> None:
        """Start with no registered referees."""
        self._referees: list[JqLibraryReferee] = []

    def register(self, referee: JqLibraryReferee) -> None:
        """Register ``referee``, raising on a double registration."""
        if referee in self._referees:
            raise ValueError("this jq library referee is already registered")
        self._referees.append(referee)

    async def reports(self, changes: Mapping[str, str | None]) -> list[str]:
        """Every referee's report on ``changes``, in registration order.

        An answer that is not a sequence of strings is the referee's bug and raises ``TypeError`` naming the
        referee; a referee that raises fails the gather.
        """
        lines: list[str] = []
        for referee in list(self._referees):
            answer = await referee(changes)
            if not _is_report(answer):
                raise TypeError(
                    f"referee {referee_name(referee)} answered {answer!r}; a jq library referee answers a list of str"
                )
            lines.extend(answer)
        return lines

    def reset(self) -> None:
        """Clear every registered referee (called on each ``start()``)."""
        self._referees.clear()


__all__ = ["JqLibraryRefereeRegistry"]
