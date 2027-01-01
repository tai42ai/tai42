"""Runtime-native builtin tools shipped with the OS.

Each module registers its tool through the ``tai42_app`` handle
(``@tai42_app.tools.tool``) exactly as an external plugin would; there is no
default module list, so a deployment opts each module in by naming it in a
manifest ``tools[].module`` entry. Most are runtime-native — with no HTTP route
equivalent by nature — and the ``doors`` tools are the in-process face of a
platform door that ALSO serves external callers over HTTP, a DISTINCT surface:
the deployment self-calling its own door under the run's identity, with no HTTP
request and no key. The tools are ``document_link_to_text`` (read a document by a
link, a ``data:`` address, a stored file's key or a served reference),
``interactions`` (the ``ask`` human-in-the-loop tool and ``interaction_answer``,
the answer door's tool face), ``sessions`` (``session_wait`` — a run reads
the turn of an input it sent a session its principal owns), ``connections``
(``connection_request`` — a session's engine asks its owner to connect a service),
``get_pairing_code`` (mint a single-use pair code for a channel conversation),
``conversation_language`` (a run states the language its conversation is held in),
``working_signal`` (a run shows or stops its conversation's working-on-it indicator), and ``doors``
(``send_conversation_message`` / ``send_conversation_event`` — self-call the
message/event conversation doors under the run's identity).

Management capabilities are not builtin tool modules: they live in the
operations layer and project onto the MCP tool surface directly from the
operations registry (gated by the manifest ``api_tools`` block), so there is no
hand-written management-tool module to opt in.
"""
