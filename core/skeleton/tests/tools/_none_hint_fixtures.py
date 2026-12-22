"""A test-only tool whose return hint is ``None`` itself: this module does not postpone its annotations."""

from tai42_contract.app import tai42_app


@tai42_app.tools.tool
def silent() -> None:
    """Return nothing."""
