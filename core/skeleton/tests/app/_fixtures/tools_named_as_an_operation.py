"""Fixture tool module whose base tool has the name of a built-in operation's tool: ``list_tools``."""

from tai42_contract.app import tai42_app


@tai42_app.tools.tool
def list_tools(text: str) -> str:
    """Echo the text back."""
    return text
