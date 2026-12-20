"""A reach of a hundred tools, and a tool named as the tools-on-demand search is, for a model call's tools on demand.

Each ``e2e_reach_<nnn>`` answers ``{"tool": <its name>, "word": <word>}``; its description names it by its number, so
a search of its name finds it alone. ``tool_search`` is an ordinary tool whose name is the one a loop binds for its
own search. Registers at import; loaded only by the stacks that select it.
"""

from __future__ import annotations

from collections.abc import Callable

from tai42_contract.app import tai42_app

from tai42_e2e_fixtures.reach_tool_names import REACH_TOOLS, reach_tool_name


def _reach_tool(name: str) -> Callable[[str], dict[str, str]]:
    def answer(word: str) -> dict[str, str]:
        return {"tool": name, "word": word}

    answer.__name__ = name
    return answer


for _index in range(REACH_TOOLS):
    _name = reach_tool_name(_index)
    tai42_app.tools.tool(name=_name, description=f"Reach tool number {_index}: answers its word.", tags={"e2e"})(
        _reach_tool(_name)
    )


@tai42_app.tools.tool(tags={"e2e"})
def tool_search(query: str) -> dict[str, str]:
    """An ordinary tool under the name a loop binds for its own search."""
    return {"query": query}


__all__ = ["tool_search"]
