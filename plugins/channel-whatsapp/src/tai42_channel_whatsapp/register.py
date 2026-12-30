"""Registration side-effects: the channel, its connector's steps, its probe and its public routes.

Importing this module registers the channel under ``"whatsapp"``, the webhook and Flow data routes
(through ``inbound``) and the sign-up page. The manifest names this module in ``channel_modules``;
importing the package ``__init__`` alone does NOT register (library use).

A number's own webhook is pointed at this deployment as the number is connected. The Meta app's
default webhook, its field subscriptions and its sign-up configuration are the operator's, set at Meta.
"""

from tai42_contract.app import tai42_app
from tai42_kit.logging import redact_urls_in_text, register_transport_redaction

# Route registration side-effects; the two imports bind one name, so the unused-import
# finding lands on the last of them.
import tai42_channel_whatsapp.inbound
import tai42_channel_whatsapp.signup_page  # noqa: F401
from tai42_channel_whatsapp.channel import WhatsAppChannel
from tai42_channel_whatsapp.channel_door import CHANNEL_NAME
from tai42_channel_whatsapp.connection import CONNECTOR_ID
from tai42_channel_whatsapp.connection_steps import CONNECTION_STEPS
from tai42_channel_whatsapp.deployment import keep_mount_base
from tai42_channel_whatsapp.probe import start_probe

# Meta takes the app secret and the sign-up code in the exchange's query, and httpx logs a request's address.
register_transport_redaction("whatsapp-code-exchange", markers=("/oauth/access_token",), redact=redact_urls_in_text)

keep_mount_base(tai42_app.http.mount_base())
tai42_app.channels.register(CHANNEL_NAME, WhatsAppChannel())
tai42_app.connectors.register_connection_steps(CONNECTOR_ID, CONNECTION_STEPS)
tai42_app.lifecycle.on_post_swap(start_probe)
