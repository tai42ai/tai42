"""The sign-up page: it opens the manager bot's chat, says each step made there, and ends at the callback page."""

from __future__ import annotations

from html import escape

from tai42_kit.page_style import THEMED_PAGE_STYLE

#: The page's own script and style and its same-origin reads, and nothing else.
SIGNUP_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'"
    ),
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

#: What a person reads wherever a sign-up stops short.
NOT_FINISHED = "The connect did not finish. Start again from the Connectors screen."

_TITLE = "Connect a Telegram bot"
_LINE = (
    "Open Telegram, press Start, then tap Create my bot. The bot connects to this deployment when Telegram confirms it."
)
_FETCHING = "Fetching the bot's token from the manager bot…"

_LINK_STYLE = (
    "a{display:inline-block;font-size:1rem;padding:.6rem 1.4rem;color:ButtonText;background:ButtonFace;"
    "border:1px solid ButtonBorder;border-radius:.3rem;text-decoration:none}"
)

# Constant: it reads the ticket and the callback page off the body, and the flow's state off the page's own address.
_SCRIPT = f"""
const {{ ticket, callback }} = document.body.dataset;
const line = document.getElementById("status");
const link = document.getElementById("open");

function finish() {{
  const target = new URL(callback, location.href);
  target.searchParams.set("state", new URLSearchParams(location.search).get("state"));
  target.searchParams.set("code", ticket);
  location.replace(target);
}}

async function readStep() {{
  const answer = await fetch("signup/status/" + ticket);
  if (answer.status === 404) return {{ step: "gone" }};
  if (!answer.ok) throw new Error("the status answered " + answer.status);
  return (await answer.json()).data;
}}

async function follow() {{
  let read = null;
  try {{
    read = await readStep();
  }} catch (error) {{
    console.error("the sign-up's status could not be read; the next read follows", error);
  }}
  if (read?.step === "gone") {{
    line.textContent = "{NOT_FINISHED}";
    return;
  }}
  if (read?.step === "created") {{
    line.textContent = "Your bot @" + read.username + " is created. Finishing…";
    finish();
    return;
  }}
  if (read?.step === "started") line.textContent = "Telegram opened. Tap Create my bot in the chat.";
  setTimeout(follow, 2000);
}}

if (link) {{
  link.addEventListener("click", () => {{
    line.textContent = "Waiting for Telegram…";
    follow();
  }}, {{ once: true }});
}} else {{
  finish();
}}
"""


def render_connect_page(manager_username: str, ticket: str, callback_path: str) -> str:
    """The page of a connect: the link into the manager bot's chat, and the status line its press starts."""
    address = f"https://t.me/{manager_username}?start={ticket}"
    link = f'<p><a id="open" href="{escape(address)}" target="_blank" rel="noopener">Open Telegram</a></p>'
    return _page(f"<p>{_LINE}</p>\n{link}\n{_status('')}", ticket, callback_path)


def render_reconnect_page(ticket: str, callback_path: str) -> str:
    """The page of a reconnect: it goes on to the callback page at once."""
    return _page(_status(_FETCHING), ticket, callback_path)


def render_refused_page() -> str:
    """The page of a sign-up that cannot run: the one line, and nothing to press."""
    return _document("<body>", _status(NOT_FINISHED))


def _status(text: str) -> str:
    return f'<p id="status" role="status">{escape(text)}</p>'


def _page(content: str, ticket: str, callback_path: str) -> str:
    body = f'<body data-ticket="{escape(ticket)}" data-callback="{escape(callback_path)}">'
    return _document(body, f"{content}\n<script>{_SCRIPT}</script>")


def _document(body: str, content: str) -> str:
    return (
        "<!doctype html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{_TITLE}</title>\n<style>{THEMED_PAGE_STYLE}{_LINK_STYLE}</style></head>\n"
        f"{body}\n<h1>{_TITLE}</h1>\n{content}\n</body></html>\n"
    )
