"""Connector registry — the engine's in-memory map of the installed items' connectors.

The skeleton ships NO concrete connector. Registration is manifest-driven: each
``connectors`` entry in the manifest is registered through
``tai42_app.connectors.register_connector(entry)`` during boot/reload, which
forwards to :func:`tai42_skeleton.connectors.providers.registry.register_connector`.
"""
