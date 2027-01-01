"""The public page a number is signed up on: it runs Meta's Embedded Signup and ends the connect with its code.

The page holds no secret and nothing of the request: its script reads the flow's ``state`` from the
address, and sends the browser to the deployment's callback page with it, the code and the number.
"""

from __future__ import annotations

import logging
from html import escape
from typing import Final

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door
from tai42_kit.page_style import THEMED_PAGE_STYLE
from tai42_kit.settings import NotConfiguredError, require

from tai42_channel_whatsapp.settings import whatsapp_settings

logger = logging.getLogger(__name__)

SIGNUP_DOOR = DoorDeclaration(
    name="plugin:tai42/channel-whatsapp:public",
    identity="public",
    thread="none",
    may_start=(),
    studio_page=None,
    owner="tai42/channel-whatsapp",
)
register_door(SIGNUP_DOOR)

_HEADERS: Final = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "base-uri 'none'; frame-ancestors 'none'",
}

# The code comes from the login's answer and the number from a message of the dialog, in either order.
_SCRIPT: Final = """
(() => {
  const button = document.getElementById("continue");
  const status = document.getElementById("status");
  const state = new URLSearchParams(location.search).get("state");
  const finishes = ["FINISH", "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING"];
  let code = null;
  let number = null;

  const stop = () => {
    status.textContent = "The connect did not finish. Start again from the Connectors screen.";
  };

  const finish = () => {
    if (!code || !number) return;
    const query = new URLSearchParams({
      state,
      code,
      phone_number_id: number.phone_number_id || "",
      messaging_account_ids: (number.messaging_account_ids || []).join(","),
    });
    location.assign(`${button.dataset.callback}?${query}`);
  };

  addEventListener("message", (event) => {
    if (!/^https:\\/\\/([a-z0-9-]+\\.)*facebook\\.com$/.test(event.origin)) return;
    let message;
    try {
      message = JSON.parse(event.data);
    } catch {
      return; // Meta's script posts messages of its own that are not JSON.
    }
    if (message?.type !== "WA_EMBEDDED_SIGNUP") return;
    if (!finishes.includes(message.event)) {
      stop();
      return;
    }
    number = message.data;
    finish();
  });

  button.addEventListener("click", () => {
    if (!state || !window.FB) {
      stop();
      return;
    }
    code = null;
    number = null;
    status.textContent = "Waiting for Meta…";
    FB.login(
      (response) => {
        code = response.authResponse?.code;
        if (code) finish();
        else stop();
      },
      {
        config_id: button.dataset.config,
        response_type: "code",
        override_default_response_type: true,
        extras: {
          version: "v5",
          features: [{ name: "whatsapp_business_app_onboarding", enabled: false }],
        },
      },
    );
  });

  window.fbAsyncInit = () => {
    FB.init({ appId: button.dataset.app, version: button.dataset.version });
  };
  const sdk = document.createElement("script");
  sdk.src = "https://connect.facebook.net/en_US/sdk.js";
  sdk.addEventListener("error", stop);
  document.head.append(sdk);
  if (!state) stop();
})();
"""


def _page(*, app_id: str, config_id: str, graph_version: str, callback_path: str) -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect a WhatsApp number</title>
<style>{THEMED_PAGE_STYLE}</style>
</head>
<body>
<h1>Connect a WhatsApp number</h1>
<p>Sign in with Meta, pick the number and finish the dialog. The number connects to this deployment when the dialog \
finishes. A number still in use in the WhatsApp Business app cannot connect: take it out of the app first.</p>
<button id="continue" type="button" data-app="{escape(app_id)}" data-config="{escape(config_id)}" \
data-version="{escape(graph_version)}" data-callback="{escape(callback_path)}">Continue with Meta</button>
<p id="status" role="status"></p>
<script>{_SCRIPT}</script>
</body>
</html>
"""


@tai42_app.http.custom_route(
    "/signup",
    door=SIGNUP_DOOR.name,
    methods=["GET"],
    summary="The page a WhatsApp number is signed up on with Meta",
    tags=["channels"],
    response_model=None,
    no_body_reason="An HTML page",
    success_media_types={"GET": ("text/html",)},
)
async def whatsapp_signup_page(request: Request) -> Response:  # noqa: ARG001 - a route's parameter; the page is the same for all
    """The sign-up page; a logged 500 where the deployment names no Meta app or no sign-up configuration."""
    settings = whatsapp_settings()
    try:
        app_id = require(settings.app_id, "WhatsApp channel", "CHANNEL_WHATSAPP_APP_ID")
        config_id = require(settings.signup_config_id, "WhatsApp channel", "CHANNEL_WHATSAPP_SIGNUP_CONFIG_ID")
    except NotConfiguredError:
        logger.exception("whatsapp sign-up page: a setting it needs is unset")
        return JSONResponse({"error": "channel misconfigured"}, status_code=500)
    page = _page(
        app_id=app_id,
        config_id=config_id,
        # The Graph address ends with the version Meta's script is initialised with.
        graph_version=settings.api_base_url.rsplit("/", 1)[-1],
        callback_path=tai42_app.http.hosted_ui().oauth_callback_path,
    )
    return HTMLResponse(page, headers=_HEADERS)
