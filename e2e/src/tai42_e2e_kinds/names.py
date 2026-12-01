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

HOSTLESS_KIND: Final = "e2e-hostless-kind"
LATE_HOSTS_KIND: Final = "e2e-late-hosts-kind"
SHORT_STATE_KIND: Final = "e2e-short-state-kind"
LONG_STATE_KIND: Final = "e2e-long-state-kind"
ZERO_STATE_KIND: Final = "e2e-zero-state-kind"
REMOVING_KIND: Final = "e2e-removing-kind"
ONCE_REMOVING_KIND: Final = "e2e-once-removing-kind"

TRANSIENT_KIND: Final = "e2e-transient-kind"
#: The deployment setting that loads the transient kind where it reads ``true``.
TRANSIENT_KIND_LOADED: Final = "E2E_TRANSIENT_KIND_LOADED"

#: The state lifetime the short-state kind declares, in seconds.
SHORT_STATE_SECONDS: Final = 6
#: The state lifetime the long-state kind declares, in seconds: past every session's lifetime limit.
LONG_STATE_SECONDS: Final = 30 * 24 * 3600

#: Each fake kind's item module, the manifest's ``agents`` row that loads it.
FAKE_KIND_MODULE: Final = "tai42_e2e_kinds.fake_kind"
SIGNIN_KIND_MODULE: Final = "tai42_e2e_kinds.signin_kind"
DOUBLED_KIND_MODULE: Final = "tai42_e2e_kinds.doubled_kind"
UNSHIPPED_KIND_MODULE: Final = "tai42_e2e_kinds.unshipped_kind"
DECLARING_KINDS_MODULE: Final = "tai42_e2e_kinds.declaring_kinds"
TRANSIENT_KIND_MODULE: Final = "tai42_e2e_kinds.transient_kind"
