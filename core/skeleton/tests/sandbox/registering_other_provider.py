"""A second provider module a manifest may name: its import registers another in-memory provider."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from .in_memory_provider import InMemorySandbox


class OtherInMemorySandbox(InMemorySandbox):
    """The in-memory provider under another name, which makes it another provider."""


tai42_app.sandboxes.register_sandbox(OtherInMemorySandbox)
