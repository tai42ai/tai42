"""The exceptions an exception was raised from or during."""

from __future__ import annotations


def exception_chain(exc: BaseException) -> list[BaseException]:
    """``exc`` and every link reached through ``__cause__`` / ``__context__``, each once."""
    links: list[BaseException] = []
    pending: list[BaseException] = [exc]
    while pending:
        link = pending.pop()
        if any(link is seen for seen in links):
            continue
        links.append(link)
        pending.extend(nxt for nxt in (link.__cause__, link.__context__) if nxt is not None)
    return links
