"""The reads the analysis reports as it evaluates, for a consumer that derives facts below its sources' first level."""

from tai42_kit.utils.data.jq_reads.paths import PathSegment
from tai42_kit.utils.data.jq_reads.values import Origin

__all__ = ["ReadListener"]


class ReadListener:
    """Told of every read the analysis records, at every depth; each method does nothing here.

    The listener is told a read at each site that reads it, with the read path's iteration bindings as numbered
    (:func:`~tai42_kit.utils.data.jq_reads.paths.read_path` drops them). A replay of a call tells again only the reads
    it numbers anew, nothing the first evaluation already told. Neither the order nor the number of tellings is a fact
    of the program, so a listener keeps what it is told as a set. The read set records only the first level of each
    source; a subclass records what it needs below it.
    """

    def key(self, origin: Origin, key: str) -> None:
        """``key`` is read by a literal key step off the value read at ``origin``."""

    def reach(self, origin: Origin, steps: tuple[PathSegment, ...]) -> None:
        """The value read at ``origin``, then ``steps``, is read beyond literal key steps.

        With no ``steps`` the value is read whole; an element step is an index, an iteration or a computed key.
        """
