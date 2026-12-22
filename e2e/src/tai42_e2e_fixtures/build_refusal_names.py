"""The env var the build-refusing probe reads, shared by the probe and the specs that set it."""

from __future__ import annotations

from typing import Final

#: While set, the build of a serving generation fails.
BUILD_REFUSED_ENV: Final = "E2E_BUILD_REFUSED"
