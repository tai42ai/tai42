"""The refusal every stage of the read analysis raises for a program it cannot read."""


class UnboundedProgramError(Exception):
    """The program holds a construct outside the analysed subset."""

    def __init__(self, reason: str) -> None:
        """``reason`` names the first construct the analysis cannot read."""
        super().__init__(reason)
        self.reason = reason
