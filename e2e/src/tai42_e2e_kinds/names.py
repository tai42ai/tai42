"""The fake items' names, their connectors' ids and their settings, as their plugin spec declares them."""

from __future__ import annotations

from typing import Final

FAKE_KIND: Final = "e2e-fake-kind"
FAKE_KIND_SETTING: Final = "E2E_FAKE_KIND_KEY"
#: The fake kind's connections setting, whose value is a list of connection entries ``{connection_id}``.
FAKE_KIND_CONNECTIONS_SETTING: Final = "E2E_FAKE_KIND_CONNECTIONS"

SIGNIN_KIND: Final = "e2e-signin-kind"
SIGNIN_CONNECTOR: Final = "e2e_kind_signin"
SIGNIN_FALLBACK_SETTING: Final = "E2E_FAKE_SIGNIN_FALLBACK"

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
DECLARING_KINDS_MODULE: Final = "tai42_e2e_kinds.declaring_kinds"
TRANSIENT_KIND_MODULE: Final = "tai42_e2e_kinds.transient_kind"

#: The fake channel item, its connector and the way of its page, offered while the deployment sets the setting.
EXTERNAL_CHANNEL: Final = "e2e-external-channel"
EXTERNAL_CONNECTOR: Final = "e2e_external"
EXTERNAL_WAY: Final = "page"
EXTERNAL_WAY_SETTING: Final = "E2E_EXTERNAL_SERVICE_ID"
#: The connector's ``form`` way, and its one field: the account to connect.
EXTERNAL_FORM_WAY: Final = "form"
EXTERNAL_FORM_FIELD: Final = "account"
#: The channel item's module, the manifest's ``channel_modules`` row that loads it.
EXTERNAL_CHANNEL_MODULE: Final = "tai42_e2e_kinds.external_channel"

#: The two fake channel items whose routes name a connection, under their registered names. The line channel's
#: connector has one ``form`` way of one secret field.
LINE_CHANNEL: Final = "e2e-line-channel"
LINE_CONNECTOR: Final = "e2e_line"
LINE_WAY: Final = "paste"
LINE_FIELD: Final = "line_key"
#: The detail the line's connection is written with once it is set up.
LINE_DETAIL: Final = "line_name"
LINE_CHANNEL_MODULE: Final = "tai42_e2e_kinds.line_channel"
#: The two-way channel's connector has a way ended on the item's own page and a ``form`` way. The credential is
#: under one field on both; the page's way asks one value of its own first.
TWO_WAY_CHANNEL: Final = "e2e-two-way-channel"
TWO_WAY_CHANNEL_CONNECTOR: Final = "e2e_two_way_channel"
TWO_WAY_SIGNUP_WAY: Final = "signup"
TWO_WAY_SIGNUP_FIELD: Final = "setup_pin"
TWO_WAY_PASTE_WAY: Final = "paste"
TWO_WAY_FIELD: Final = "account_key"
TWO_WAY_CHANNEL_MODULE: Final = "tai42_e2e_kinds.two_way_channel"
#: The settings naming the connection a send with no sender goes out from.
LINE_DEFAULT_CONNECTION_SETTING: Final = "CHANNEL_E2E_LINE_CHANNEL_DEFAULT_CONNECTION"
TWO_WAY_DEFAULT_CONNECTION_SETTING: Final = "CHANNEL_E2E_TWO_WAY_CHANNEL_DEFAULT_CONNECTION"
#: The fake tool item using the line channel's connector.
LINE_USER_MODULE: Final = "tai42_e2e_kinds.line_connection"
