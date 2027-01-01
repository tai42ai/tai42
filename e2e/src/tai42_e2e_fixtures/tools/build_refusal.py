"""Fault injection: a serving generation whose build is refused by the env it is built under.

No settings group refuses the env, so a config door lets it through and only the build fails:
while ``E2E_BUILD_REFUSED`` is set, the reload handler registered here raises, naming it."""

from __future__ import annotations

import os

from tai42_contract.app import tai42_app
from tai42_contract.errors import CallerFacingError

from tai42_e2e_fixtures.build_refusal_names import BUILD_REFUSED_ENV


@tai42_app.lifecycle.on_reload
def e2e_refuse_the_build() -> None:
    """Fail the build of a generation whose env sets ``E2E_BUILD_REFUSED``."""
    if os.environ.get(BUILD_REFUSED_ENV):
        raise CallerFacingError(f"the build is refused: {BUILD_REFUSED_ENV} is set")
