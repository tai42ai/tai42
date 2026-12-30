"""What ends with an account, printed and asked before the act that ends it."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

import typer

from tai42_cli.client import ApiClient
from tai42_cli.commands._common import ask, echo_stderr, seg
from tai42_cli.render import one_line, strip_control

_CHOICES = {
    "keep": "Keep them as mine",
    "delete": "Delete them — Everything that uses them fails from now on.",
}


def confirm_account_end(
    client: ApiClient, principals: Sequence[str], *, name: str, owned: object, owned_option: str, yes: bool
) -> None:
    """Print what ending ``principals``, one account's, does, and ask before it unless ``yes``.

    The reading goes to stderr: what they own that ``owned``, ``keep`` or ``delete``, decides, and
    what others use of theirs, each thing by its noun. Where they own any such thing and ``owned``
    is neither, a usage error names ``owned_option``. ``name`` is the account as the question names
    it; a no aborts.
    """
    name = strip_control(one_line(name))
    ends = [client.get(f"/api/auth/principals/{seg(principal)}/end") for principal in principals]
    owns: Counter[str] = Counter()
    for end in ends:
        for group in end["owns"]:
            owns[group["noun"]] += len(group["names"])
    used = [thing for end in ends for thing in end["used_by_others"]]

    lines = [f"Owns {count} {noun}" for noun, count in owns.items()] or ["Owns nothing."]
    if used:
        lines.append("Used by others:")
        lines.extend(
            f"{thing['noun']} {thing['name']} — {'; '.join(holder['summary'] for holder in thing['holders'])}"
            for thing in used
        )
    else:
        lines.append("Nothing of theirs is used by others.")
    for line in lines:
        echo_stderr(one_line(line))

    if owns:
        if not isinstance(owned, str) or owned not in _CHOICES:
            raise typer.BadParameter(f"{name} owns things: choose to keep or delete them", param_hint=owned_option)
        echo_stderr(_CHOICES[owned])
    echo_stderr("Their sessions end; their keys and private connections go; their command sandbox and its disks go.")
    if not yes:
        ask(f"Remove {name}?")
