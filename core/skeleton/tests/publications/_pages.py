"""A page kind that fronts numbered pages, and the principals it was asked to check a target for."""

from __future__ import annotations

from urllib.parse import quote


class PagesKind:
    """``pages``: its target is a page's id; it lets a person publish the page ``one`` alone."""

    label = "Pages"
    target_help = "The id of a page of yours."
    path_prefixes = ("/pages/",)

    def __init__(self, name: str = "pages") -> None:
        self.name = name
        self.checked: list[tuple[str | None, str]] = []

    def page_path(self, target: str) -> str:
        return f"/pages/{quote(target, safe='')}"

    async def check_target(self, target: str | None, *, owner: str) -> str:
        self.checked.append((target, owner))
        if target != "one":
            raise ValueError(f"no page of yours has the id {target}")
        return target
