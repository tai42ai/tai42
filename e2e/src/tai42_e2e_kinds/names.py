"""The fake kinds' names, their connector's id and their settings, as their plugin spec declares them."""

from __future__ import annotations

from typing import Final

FAKE_KIND: Final = "e2e-fake-kind"
FAKE_KIND_SETTING: Final = "E2E_FAKE_KIND_KEY"
#: The fake kind's connections setting, whose value is a list of connection ids.
FAKE_KIND_CONNECTIONS_SETTING: Final = "E2E_FAKE_KIND_CONNECTIONS"

SIGNIN_KIND: Final = "e2e-signin-kind"
SIGNIN_CONNECTOR: Final = "e2e_kind_signin"
SIGNIN_FALLBACK_SETTING: Final = "E2E_FAKE_SIGNIN_FALLBACK"

DOUBLED_KIND: Final = "e2e-doubled-kind"
DOUBLED_SETTING: Final = "E2E_DOUBLED_KEY"

UNSHIPPED_KIND: Final = "e2e-unshipped-kind"

#: Each fake kind's item module, the manifest's ``agents`` row that loads it.
FAKE_KIND_MODULE: Final = "tai42_e2e_kinds.fake_kind"
SIGNIN_KIND_MODULE: Final = "tai42_e2e_kinds.signin_kind"
DOUBLED_KIND_MODULE: Final = "tai42_e2e_kinds.doubled_kind"
UNSHIPPED_KIND_MODULE: Final = "tai42_e2e_kinds.unshipped_kind"
