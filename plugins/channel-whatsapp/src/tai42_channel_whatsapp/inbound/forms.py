"""Flow-form reply handling.

A completed WhatsApp Flow form arrives as an ``nfm_reply``. A reply whose flow
token names a pending ask is coerced to the schema's types and resolved through
the shared ladder; an ASK-LESS form's token (a ``notify`` Flow) makes it enter the
conversation as a structured participant message; a token that names no pending ask bridges the
submitted values as a fresh turn.
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any

from tai42_contract.channels import AnswerForwardError
from tai42_contract.conversations import InboundRejectionReason
from tai42_kit.conversations.entry_params import put_entry_param
from tai42_kit.interactions import entered_form

from tai42_channel_whatsapp.channel_door import CHANNEL_DOOR_NAME
from tai42_channel_whatsapp.connection import SendingNumber
from tai42_channel_whatsapp.correlation import peek_pending
from tai42_channel_whatsapp.flow_form_sidecar import get_cached_flow_form
from tai42_channel_whatsapp.flow_token import NoticeFormToken, read_flow_token
from tai42_channel_whatsapp.flows_choices import chips_single_pick
from tai42_channel_whatsapp.flows_components import split_range_values
from tai42_channel_whatsapp.flows_date_time import joined_schema, joined_values
from tai42_channel_whatsapp.inbound.answers import bridge_inbound, resolve_answer
from tai42_channel_whatsapp.inbound.params import merged_params
from tai42_channel_whatsapp.inbound.rejection import notify_rejected

logger = logging.getLogger(__name__)


def _extract_form_response(interactive: dict[str, Any]) -> dict[str, Any] | None:
    """The parsed form response from an ``nfm_reply``, or ``None`` when malformed.

    Meta wraps the completed form as a JSON string in
    ``interactive.nfm_reply.response_json``; a missing field, a non-string value,
    invalid JSON, or a JSON value that is not an object all yield ``None`` (the
    caller sends the unreadable notice).
    """
    nfm = interactive.get("nfm_reply")
    if not isinstance(nfm, dict):
        return None
    raw = nfm.get("response_json")
    if not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def coerce_value(value: Any, prop: Any) -> Any:
    """One form value coerced to its schema type.

    Flow number inputs arrive as strings, so ``integer``/``number``/``boolean`` are coerced ONLY
    when the value is a string (an OptIn may already deliver a bool). A CheckboxGroup (an array
    field) returns a list of selected strings — delivered as a JSON list, so it passes through
    unchanged. A value that fails coercion is returned raw — the claim then refuses it
    and the ask stays open.
    """
    if isinstance(prop, dict) and prop.get("type") == "array":
        # A CheckboxGroup delivers a JSON list of the selected option values; pass it through
        # as the list answer (a non-list arrival is returned raw so the claim refuses it).
        return value
    if isinstance(prop, dict) and chips_single_pick(prop):
        # A single-pick ChipsSelector delivers a ONE-element list; unwrap it to the string the
        # schema declares. A list of any other length is forwarded raw so the claim
        # refuses it.
        return value[0] if isinstance(value, list) and len(value) == 1 else value
    if not isinstance(prop, dict) or not isinstance(value, str):
        return value
    prop_type = prop.get("type")
    try:
        if prop_type == "integer":
            return int(value)
        if prop_type == "number":
            number = float(value)
            # A non-finite float (inf/nan from e.g. "1e999"/"nan") passes jsonschema
            # yet serializes to null downstream; forward the raw string so the
            # claim refuses it, the same convention a non-numeric string takes.
            return number if math.isfinite(number) else value
        if prop_type == "boolean":
            return _coerce_bool(value)
    except ValueError:
        return value
    return value


def left_empty(value: Any) -> bool:
    """Whether ``value`` is the empty value a Flow control reports for a field the participant left empty.

    ``""`` on a text control (every control starts from its ``init-value``, the empty string when
    nothing is prefilled), ``[]`` on a CheckboxGroup or a single-pick ChipsSelector. Such a field is
    not answered.
    """
    return value == "" or value == []


def _coerce_bool(value: str) -> bool:
    """A ``"true"``/``"false"`` string as a bool, else raise ``ValueError``."""
    lowered = value.strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    raise ValueError(f"not a boolean string: {value!r}")


def _submitted_values(response: dict[str, Any]) -> dict[str, Any]:
    """The values a completed Flow submitted: its ``response_json`` object minus the ``flow_token``."""
    return {key: value for key, value in response.items() if key != "flow_token"}


def _coerce_form_answer(
    response: dict[str, Any], schema: dict[str, Any] | None, labels: dict[str, str]
) -> dict[str, Any]:
    """The form answer forwarded to the door.

    ``response`` minus ``flow_token``, each key mapped from its completion-payload label
    back to the schema key through ``labels`` (the payload-label → schema-key reverse map),
    then each value coerced by that schema key's type. A response key absent from
    ``labels`` is a payload label the map does not know: it is forwarded under its OWN
    key with a WARNING (never dropped), uncoerced.

    A ``rangeStart`` pair drawn as ONE range control returns its value as a ``{start-date,
    end-date}`` object under the START's key; :func:`split_range_values` splits it back onto the
    two schema date keys, so the forwarded answer is always the two scalar date strings.

    A date and time drawn as two controls comes back as the one field's instant in the form's zone
    (:func:`~tai42_channel_whatsapp.flows_date_time.joined_values`); with one of the two filled the
    door refuses it.

    A field left empty (:func:`left_empty`, a range end included) is not answered: its key is
    absent from the answer, as for an optional property JSON Schema leaves unset, so a required
    one is refused as missing.
    """
    properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
    props = properties if isinstance(properties, dict) else {}
    coerced: dict[str, Any] = {}
    for key, value in _submitted_values(response).items():
        schema_key = labels.get(key)
        if schema_key is None:
            logger.warning("whatsapp nfm_reply carried unknown payload label %r; forwarding under its own key", key)
            schema_key = key
        coerced[schema_key] = coerce_value(value, props.get(schema_key))
    answer = {key: value for key, value in split_range_values(props, coerced).items() if not left_empty(value)}
    return joined_values(schema, answer, half=True)


async def handle_form_reply(
    interactive: dict[str, Any],
    number: SendingNumber,
    wa_id: str,
    wamid: str,
    params: dict[str, str],
    *,
    reply_to_medium_message_id: str | None,
) -> None:
    """A completed Flow form (``nfm_reply``): answer the pending form question, else bridge it; refuse a malformed one.

    The reply matches ONLY when its ``flow_token`` carries the pending ask's
    ``interaction_id``. A reply whose token names no pending ask of the pair (a
    withdrawn, lapsed or already-answered ask, another ask's token, or no ask at all)
    is still the participant's completed form: it bridges as a fresh turn carrying the
    submitted values — as readable text (one ``label: value`` line per value; a form that
    carried only its token reads ``{}``), as the turn's ``form`` and, when the token is a
    string, the question's id it carries under the ``flow_token`` entry parameter (a token this
    channel did not make, as it is), the way a stale tap carries
    ``reply_id`` — so the conversation decides what the late form means. The
    values ride keyed as the Flow submitted them: the schema that would map them back to
    the ask's property names is gone with the ask. A ``response_json`` that is not a JSON
    object carries no values to bridge and no text the intake would take: it is logged with a
    warning, the participant gets one ``UNREADABLE`` rejection notice, and its ``wamid`` is
    marked handled, so a redelivery sends no second notice.
    ``params`` are the message-level referral entries and ``reply_to_medium_message_id`` the
    ``wamid`` the reply quotes, both carried on the answer and on a bridged turn. The pending ask
    is peeked before the destructive pop so a non-answer never claims a live ask a concurrent
    genuine reply could still answer.

    An ASK-LESS form's token (a ``notify`` Flow) branches out BEFORE any pending peek: it has no
    reservation and must never answer — or disturb — a question pending on the same pair.
    """
    response = _extract_form_response(interactive)
    if response is None:
        logger.warning(
            "whatsapp nfm_reply %s carried no JSON-object response_json; sending the unreadable notice", wamid
        )
        await notify_rejected(
            number.phone_number_id, wa_id, wamid, kind="form", reason=InboundRejectionReason.UNREADABLE
        )
        return

    flow_token = response.get("flow_token")
    token = read_flow_token(flow_token)
    if isinstance(token, NoticeFormToken):
        await _handle_notify_form_reply(
            response,
            token,
            number,
            wa_id,
            wamid,
            params,
            reply_to_medium_message_id=reply_to_medium_message_id,
        )
        return

    pending = await peek_pending(number.phone_number_id, wa_id)
    if pending is None or token is None or token.interaction_id != pending.correlation.interaction_id:
        entered = entered_form(_submitted_values(response), None, None)
        form_params: dict[str, str] = {}
        named = flow_token if token is None else token.interaction_id
        put_entry_param(form_params, "flow_token", named, door=CHANNEL_DOOR_NAME)
        await bridge_inbound(
            number.phone_number_id,
            wa_id,
            entered.text,
            wamid,
            form=entered.form,
            params=merged_params(params, form_params),
            reply_to_medium_message_id=reply_to_medium_message_id,
        )
        return

    # A matched completed form: map the label-keyed response back to the schema keys,
    # coerce to the schema's types, and resolve via the shared ladder. The wamid dedupe
    # upstream guards a redelivery, so no destructive claim is needed before the ladder's
    # own peek. A form ask always reserves its payload-label map; a record that lost it is
    # corruption, raised loudly (never a silent identity map).
    if pending.form_names is None:
        raise AnswerForwardError(
            f"cannot decode the form reply for {wamid}: the pending record for question "
            f"{token.interaction_id} is missing its payload-label map"
        )
    answer = _coerce_form_answer(response, pending.schema, pending.form_names)
    await resolve_answer(
        number,
        wa_id,
        wamid,
        answer,
        pending,
        params=params or None,
        reply_to_medium_message_id=reply_to_medium_message_id,
    )


async def _handle_notify_form_reply(
    response: dict[str, Any],
    token: NoticeFormToken,
    number: SendingNumber,
    wa_id: str,
    wamid: str,
    params: dict[str, str],
    *,
    reply_to_medium_message_id: str | None,
) -> None:
    """A completed ASK-LESS form (a ``notify`` Flow) entered into the conversation as a structured message.

    No reservation exists for it — the token itself carries the schema hash, which
    resolves the answer schema AND its payload-label reverse map from the durable
    sidecar. On a hit the response's label-keyed answers are mapped back to the schema
    keys and coerced to its types; on a miss the values are forwarded RAW under their
    label keys — the reply DEGRADES, never drops, and never 5xx's into a
    permanent Meta redelivery loop. The rendered ``label: value`` text (compact JSON for
    an empty form — never blank) is the turn every consumer sees; the structured copy
    rides beside it through the bridge's ``form`` seam, ``params`` carry any
    message-level referral entries and ``reply_to_medium_message_id`` the ``wamid`` it quotes.
    """
    cached = await get_cached_flow_form(token.schema_hash)
    if cached is None:
        logger.warning(
            "no cached answer schema for whatsapp notify-form reply %s (hash %s); forwarding raw values",
            wamid,
            token.name,
        )
        schema = None
        form = _submitted_values(response)
    else:
        schema = cached.schema
        form = _coerce_form_answer(response, schema, cached.names)
    # Each date and time was joined in the zone its schema carries; no clock time is left to read.
    entered = entered_form(form, joined_schema(schema), None)
    await bridge_inbound(
        number.phone_number_id,
        wa_id,
        entered.text,
        wamid,
        form=entered.form,
        params=params or None,
        reply_to_medium_message_id=reply_to_medium_message_id,
        form_tag=token.form_tag,
    )
