"""Which chained calls a park is nested under, and which of them a fire inside the platform's drive may name."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from tai42_contract.interactions import chained_lineage

from tai42_skeleton.runs.chokepoint import get_resume_lineage, resume_lineage

__all__ = ["chain_keys_admitted", "park_chain_keys"]


def park_chain_keys() -> tuple[str, ...]:
    """The chain keys a park records: the lineage it inherits, then the chained calls this run crossed, outermost first.

    Inside a platform drive the lineage of the interaction being driven comes first (a re-park is
    nested under every chained call its resumed run was), followed by each key of the chained
    calls whose run face this context crossed (:func:`~tai42_contract.interactions.chained_lineage`)
    not already in it, in order — so a driver re-binding its captured routing adds nothing and a
    new nested chained call is appended. Outside a drive it is the crossed chained lineage alone;
    a park the dispatcher raises itself under its own routing records nothing of that routing.
    """
    inherited = get_resume_lineage()
    return inherited + tuple(key for key in chained_lineage() if key not in inherited)


@contextmanager
def chain_keys_admitted(chain_keys: Sequence[str]) -> Iterator[None]:
    """Admit, inside the platform's drive, the fires towards ``chain_keys``, outermost first, beside its own lineage.

    Only a driver that fires towards a run the driven question did not record names keys here, around that fire alone.
    """
    inherited = get_resume_lineage()
    with resume_lineage((*inherited, *(key for key in chain_keys if key not in inherited))):
        yield
