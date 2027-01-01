"""A plugin module whose page kind takes the name of a kind of the platform's own."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from ._pages import PagesKind

tai42_app.page_kinds.register(PagesKind("files"))
