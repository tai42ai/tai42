"""A provider module as a manifest names one: its import registers the in-memory provider."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from .in_memory_provider import InMemorySandbox

tai42_app.sandboxes.register_sandbox(InMemorySandbox)
