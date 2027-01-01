"""A plugin module that registers the page kind ``pages`` on the app at its import."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from ._pages import PagesKind

tai42_app.page_kinds.register(PagesKind())
