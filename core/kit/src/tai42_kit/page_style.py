"""The look of the small standalone HTML pages the platform and its plugins serve, as CSS for a ``<style>`` element."""

from __future__ import annotations

from typing import Final

#: The centred single-column page, in the browser's default colours.
CENTERED_PAGE_STYLE: Final = "body{font-family:system-ui,sans-serif;margin:3rem;text-align:center}"

#: The same page in the reader's own theme, light or dark: the browser colours the page and its controls.
THEMED_PAGE_STYLE: Final = ":root{color-scheme:light dark}" + CENTERED_PAGE_STYLE
