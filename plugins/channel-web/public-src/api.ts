/**
 * The chat page's HTTP seam onto its own public routes under this deployment's
 * web-channel mount.
 *
 * There is NO credential to attach: the visitor's session cookie for this chat is
 * `HttpOnly` and rides every same-origin request on its own, so these calls send
 * no auth header and read no token. Responses use the platform envelope —
 * `{"data": …}` on success, `{"error": …}` (plus a `"code"` on the refusals the
 * page acts on programmatically) on failure.
 *
 * Every non-2xx becomes a {@link ChatApiError} carrying the status, the machine
 * `code` when the door sent one, the door's own `reason` when it gave one, and a
 * message already written for a VISITOR to read, drawn from the page's
 * replies (`@/words`): a shed or overflow says the assistant is busy, an unrouted
 * identity says the chat is not available. The door's own wording is never drawn —
 * it is logged verbatim so a raw diagnostic stays reachable without ever reaching
 * the transcript.
 */
import { formUpdateOf } from '@/frame-parse';
import { sseOpenToken } from '@/sse';
import type { FormUpdate, ReactionEvent } from '@/transcript-model';
import { type ReplyCode, replyText } from '@/words';

/**
 * This deployment's absolute mount prefix for the web channel, read at runtime from
 * the shell the page door served: it writes the actual mount onto `#root`'s
 * `data-api-base`, so a remapped mount is followed rather than the default assumed.
 * A missing base is a loud throw — never a silent fall back to a default prefix.
 */
function apiBase(): string {
  const base = document.getElementById('root')?.dataset.apiBase;
  if (base === undefined || base.trim() === '') {
    throw new Error(
      'the chat page shell carries no data-api-base — the API base cannot be derived',
    );
  }
  return base;
}

/**
 * The path this deployment is served under, read from the shell's `data-deployment-root`:
 * empty at the host's root. A missing attribute is a loud throw, as a missing base is.
 */
function deploymentRoot(): string {
  const root = document.getElementById('root')?.dataset.deploymentRoot;
  if (root === undefined) {
    throw new Error(
      'the chat page shell carries no data-deployment-root — a served picture has no address',
    );
  }
  return root;
}

/** The address a media source is fetched from: the platform's root-relative served
 * reference under this deployment's root, any other source as it is. */
export function servedMediaSrc(source: string): string {
  return source.startsWith('/') ? `${deploymentRoot()}${source}` : source;
}

/** The door signals "your cookie resolves to no session on this web route" with
 * this code; the page answers by asking the visitor to reload (the chat URL mints
 * a fresh session for the route it belongs to). */
export const SESSION_MISSING_CODE = 'session_missing';

/** The deployment runs no store, so the stream can only ever refuse. */
export const STORE_OFF_CODE = 'web_transcript_store_off';

/** A door refusal, already worded for the visitor. `reason` is the door's own reason
 * for refusing the content (the answer and reaction doors send one), `null` when it gave
 * none. */
export class ChatApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly reason: string | null;

  constructor(message: string, status: number, code: string | null, reason: string | null = null) {
    super(message);
    this.name = 'ChatApiError';
    this.status = status;
    this.code = code;
    this.reason = reason;
  }
}

/** No door was reached, already worded for the visitor. */
class NetworkError extends Error {}

/** `fetch`, whose failure to reach the door is a {@link NetworkError}. A call its own
 * `signal` aborted rejects with the abort. */
async function reach(url: string, init: RequestInit): Promise<Response> {
  try {
    return await fetch(url, init);
  } catch (error) {
    if (init.signal?.aborted === true) throw error;
    console.error(`${url} was not reached`, error);
    throw new NetworkError(replyText('network_error'), { cause: error });
  }
}

/** What the visitor reads for a call that failed: the error's own words where it carries
 * them, the general one for a fault of the page or of a door's answer, which is logged. */
export function visitorMessage(error: unknown): string {
  if (error instanceof ChatApiError || error instanceof NetworkError) return error.message;
  console.error('a call of the chat page failed', error);
  return replyText('failed');
}

/** True when the failure means the visitor's session is gone and only a reload
 * (which re-mints the cookie) can recover it. */
export function isSessionMissing(error: unknown): boolean {
  return error instanceof ChatApiError && error.code === SESSION_MISSING_CODE;
}

/** True when the deployment has no store — a terminal refusal, so the
 * stream must stop reconnecting rather than replay it on every backoff. */
export function isStoreOff(error: unknown): boolean {
  return error instanceof ChatApiError && error.code === STORE_OFF_CODE;
}

/** The message door's code for an attachment it can no longer bind to the message:
 * its pending record expired or was never this visitor's. */
const ATTACHMENT_GONE_CODE = 'media_unbindable';

/** True when a send was refused because one of its attachments can no longer be
 * bound. Terminal for that one message: re-sending the same ids can only be refused
 * again, so the bubble says the attachment is gone instead of offering a retry. */
export function isAttachmentGone(error: unknown): boolean {
  return error instanceof ChatApiError && error.code === ATTACHMENT_GONE_CODE;
}

/**
 * The longest `text` the message door accepts. Mirrored by the composer, which
 * stops the visitor at the field rather than letting the door refuse a message
 * they have already sent. The composer's cap counts UTF-16 units where the door
 * counts code points, so it is the stricter of the two and can never let through
 * a text the door would reject.
 */
export const MAX_MESSAGE_CHARS = 8000;

/**
 * One door, in the two words a refusal needs from it: what was being attempted
 * (logged), and the reply that names the thing they were sending when the door would
 * not take it (the texts' `{subject}`).
 */
interface Door {
  readonly what: string;
  readonly subject: ReplyCode;
}

const MESSAGE_DOOR: Door = { what: 'sending a message', subject: 'subject_message' };
const UPLOAD_DOOR: Door = { what: 'uploading a file', subject: 'subject_request' };
const QUESTION_DOOR: Door = { what: 'answering a question', subject: 'subject_answer' };
const FORM_DOOR: Door = { what: 'submitting a form', subject: 'subject_form' };
const REACTION_DOOR: Door = { what: 'updating a form', subject: 'subject_form' };
const MESSAGE_REACTION_DOOR: Door = {
  what: 'reacting to a message',
  subject: 'subject_request',
};
const ROTATE_DOOR: Door = { what: 'starting a new conversation', subject: 'subject_request' };
const STREAM_DOOR: Door = { what: 'opening the chat stream', subject: 'subject_request' };

/** The replies the doors' own codes name, whatever the status. */
const DOOR_CODE_REPLIES: ReadonlyMap<string, ReplyCode> = new Map(
  Object.entries({
    // An attachment the door can no longer bind is refused on every re-send of the
    // same ids: the sentence names the one thing that changes the outcome.
    media_unbindable: 'attachment_gone',
    // The rotate door refuses a new conversation on a gated route without a live code.
    entry_refused: 'entry_refused',
    // The answer's content was refused: the question may be answered again, or no longer.
    answer_refused: 'answer_rejected',
    answer_retries_spent: 'answer_rejected_final',
    // The answer did not land: the sentence names the state the card shows, its badge or
    // its clock; the question doors' not-found names no cause.
    already_answered: 'question_already_answered',
    question_closed: 'question_closed',
    question_expired: 'question_expired',
    question_gone: 'question_unavailable',
  } satisfies Record<string, ReplyCode>),
);

/** The reply for a refusal no code names, by its status. */
function statusReply(status: number): ReplyCode {
  if (status === 401) return 'session_ended';
  // The only other 403 the doors this page FETCHES emit is an origin mismatch, which
  // no reload changes: the sentence must not send the visitor after a fix that cannot
  // work. (The mint guard's `not_a_navigation` is the chat-page door's — it answers a
  // top-level navigation, never a fetch from this bundle, so it cannot land here.)
  if (status === 403) return 'wrong_site';
  if (status === 404) return 'not_listening';
  if (status === 429 || status === 503) return 'busy';
  if (status === 501) return 'not_switched_on';
  // The body never reached the door's field rules — it was refused at the size cap
  // — so the same bytes are refused again every time. The sentence names the one
  // thing that changes the outcome instead of promising a retry that cannot work.
  if (status === 413) return 'too_long';
  // A 400 or 422 is the door's own refusal of the content, worded for whoever wrote
  // the request ("invalid request body: text: String should have at most 8000
  // characters"). It is logged verbatim in {@link failure}; what the visitor reads
  // names the thing that was refused and nothing of the contract behind it.
  if (status === 400 || status === 422) return 'not_sent';
  return 'failed';
}

/**
 * What the visitor reads for one refusal: the reply its code names, else its status's. The
 * door's own `error` is never it: a bridge lookup failure, a queue-overflow trace, or a
 * field-level validation message is not something a visitor can act on.
 */
function friendlyMessage(
  status: number,
  code: string | null,
  reason: string | null,
  door: Door,
): string {
  const reply = (code !== null ? DOOR_CODE_REPLIES.get(code) : undefined) ?? statusReply(status);
  return replyText(reply, {
    subject: replyText(door.subject),
    reason: reason ?? '',
  });
}

interface Envelope<T> {
  readonly data?: T;
  readonly error?: string;
  readonly code?: string;
  readonly reason?: string;
}

interface Failure {
  readonly detail: string | null;
  readonly code: string | null;
  readonly reason: string | null;
}

const NO_ENVELOPE: Failure = { detail: null, code: null, reason: null };

/** The door's `error`/`code`/`reason`, or nulls when the body is not an envelope (a
 * proxy's HTML error page, an empty body). */
async function readFailure(response: Response): Promise<Failure> {
  let text: string;
  try {
    text = await response.text();
  } catch {
    return NO_ENVELOPE;
  }
  if (text === '') return NO_ENVELOPE;
  let envelope: Envelope<unknown>;
  try {
    envelope = JSON.parse(text) as Envelope<unknown>;
  } catch {
    return NO_ENVELOPE;
  }
  return {
    detail: typeof envelope.error === 'string' ? envelope.error : null,
    code: typeof envelope.code === 'string' ? envelope.code : null,
    reason: typeof envelope.reason === 'string' ? envelope.reason : null,
  };
}

async function failure(response: Response, door: Door): Promise<ChatApiError> {
  const { detail, code, reason } = await readFailure(response);
  // The door's own wording never reaches the transcript, so it is logged here —
  // a refusal stays diagnosable without a raw trace landing in a conversation.
  console.error(
    `${door.what} refused: HTTP ${String(response.status)}`,
    detail ?? '(no error body)',
  );
  return new ChatApiError(
    friendlyMessage(response.status, code, reason, door),
    response.status,
    code,
    reason,
  );
}

/** POST `body` as JSON to `door` at `url` and resolve with its answer; a non-2xx is thrown
 * as a {@link ChatApiError}. */
async function postJson(url: string, body: unknown, door: Door): Promise<Response> {
  const response = await reach(url, {
    method: 'POST',
    headers: { accept: 'application/json', 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw await failure(response, door);
  return response;
}

async function readData<T>(response: Response, what: string): Promise<T> {
  const text = await response.text();
  let envelope: Envelope<T>;
  try {
    envelope = JSON.parse(text) as Envelope<T>;
  } catch {
    throw new Error(`${what} returned a body that is not JSON`);
  }
  if (envelope.data === undefined) throw new Error(`${what} returned no data`);
  return envelope.data;
}

/** One message the door accepted: `messageId` is the id its transcript frame carries,
 * `visitorId` names the conversation it entered. */
export interface SentMessage {
  readonly messageId: string;
  readonly visitorId: string;
}

/**
 * Send one visitor message into the conversation the session cookie addresses.
 * Resolves with the bridge's `message_id` — the SAME id the transcript frame for
 * this message carries, which is what lets the page retire its optimistic bubble
 * when the real one arrives — and the `visitor_id` of the conversation the message
 * entered.
 *
 * `clientMessageId` is this message's idempotency key, matching
 * `^[A-Za-z0-9_-]{8,64}$`. The door derives a visitor-scoped provider message id
 * from it, so re-sending one whose response was lost returns the ORIGINAL
 * `message_id` rather than delivering the message a second time. Every attempt at
 * the same composed message must carry the same key.
 *
 * `replyId` is the authored id of the reply OPTION the visitor tapped, when this
 * message is a chip tap carrying one; the door threads it onto the turn as
 * `params.reply_id` so the target reads which option was chosen. Omitted from the body
 * when `null`, so a typed message's request is byte-identical to before.
 */
export async function sendMessage(
  identity: string,
  text: string,
  clientMessageId: string,
  replyId: string | null = null,
  attachmentIds: readonly string[] = [],
): Promise<SentMessage> {
  const body: {
    identity: string;
    text: string;
    client_message_id: string;
    reply_id?: string;
    attachment_ids?: string[];
  } = {
    identity,
    text,
    client_message_id: clientMessageId,
  };
  if (replyId !== null) body.reply_id = replyId;
  // Omitted from the body when empty, so a message with no attachment is
  // byte-identical to one sent before this field existed.
  if (attachmentIds.length > 0) body.attachment_ids = [...attachmentIds];
  const response = await postJson(`${apiBase()}/messages`, body, MESSAGE_DOOR);
  const data = await readData<{ message_id?: unknown; visitor_id?: unknown }>(
    response,
    'sending a message',
  );
  if (typeof data.message_id !== 'string')
    throw new Error('the message door returned no message_id');
  if (typeof data.visitor_id !== 'string')
    throw new Error('the message door returned no visitor_id');
  return { messageId: data.message_id, visitorId: data.visitor_id };
}

/** One accepted upload as the door describes it: the seam-minted capability id the
 * message wire references (`media_id`), the sniffed `kind`/`mime`, the stored `size`,
 * the SANITISED download `filename` (`null` on an inline kind), and the same-origin
 * served `url`. The url 404s until a message binds the id, so a client preview uses
 * its own `data:` URL rather than this. */
export interface UploadedAttachment {
  readonly media_id: string;
  readonly kind: string;
  readonly mime: string;
  readonly size: number;
  readonly filename: string | null;
  readonly url: string;
}

/** The raw envelope shape the upload door returns, before it is proven well-typed. */
interface UploadResponseData {
  readonly media_id?: unknown;
  readonly kind?: unknown;
  readonly mime?: unknown;
  readonly size?: unknown;
  readonly filename?: unknown;
  readonly url?: unknown;
}

/** Read one required string field off the upload response, or throw loudly naming it. */
function uploadString(data: UploadResponseData, key: 'media_id' | 'kind' | 'mime' | 'url'): string {
  const value = data[key];
  if (typeof value !== 'string') throw new Error(`the upload door returned no ${key}`);
  return value;
}

/**
 * Upload one file to the visitor's PENDING media store and resolve with the door's
 * typed record. The path names the chat the door serves the session on, and the file
 * rides as the one multipart part; there is NO credential header — the chat's session
 * cookie rides the same-origin request on its own, exactly as {@link sendMessage}.
 *
 * `signal` aborts the in-flight request (the compose tray's cancel), which rejects
 * the returned promise with the abort reason. Every non-2xx becomes a
 * {@link ChatApiError} carrying the door's `code`, which the caller maps to its own
 * inline copy.
 */
export async function uploadAttachment(
  identity: string,
  file: File,
  signal: AbortSignal,
): Promise<UploadedAttachment> {
  const form = new FormData();
  form.append('file', file, file.name);
  const response = await reach(`${apiBase()}/uploads/${encodeURIComponent(identity)}`, {
    method: 'POST',
    headers: { accept: 'application/json' },
    body: form,
    signal,
  });
  if (!response.ok) throw await failure(response, UPLOAD_DOOR);
  const data = await readData<UploadResponseData>(response, 'uploading a file');
  if (typeof data.size !== 'number') throw new Error('the upload door returned no size');
  return {
    media_id: uploadString(data, 'media_id'),
    kind: uploadString(data, 'kind'),
    mime: uploadString(data, 'mime'),
    size: data.size,
    filename: typeof data.filename === 'string' ? data.filename : null,
    url: uploadString(data, 'url'),
  };
}

/**
 * This deployment's reaction-door URL for one interaction, derived from the
 * `{interaction_id}` template the page door writes onto `#root` as
 * `data-reaction-endpoint`. That is the per-interaction react sibling of this plugin's own
 * answer door, so a web-chat form reacts through this plugin's session door (the door holds
 * the ticket server-side). A missing template is a loud throw — never a silent fall back to a
 * guessed path.
 */
function reactionEndpoint(interactionId: string): string {
  const template = document.getElementById('root')?.dataset.reactionEndpoint;
  if (template === undefined || template.trim() === '') {
    throw new Error(
      'the chat page shell carries no data-reaction-endpoint — a form reaction has nowhere to go',
    );
  }
  return template.replace('{interaction_id}', encodeURIComponent(interactionId));
}

/**
 * Round-trip one mid-form reaction and resolve with the validated form update to apply.
 * `{identity, event, values}` is POSTed same-origin to this plugin's own reaction door (the
 * chat's session cookie, which `identity` names, rides it on its own, exactly as every other
 * call here); the door returns the update.
 *
 * `imageSlots` names the form's image slots, whose values the update parser vets as an
 * image source. A non-2xx becomes a {@link ChatApiError}; a 2xx whose body is not a
 * well-formed update is logged with its body and throws LOUDLY. The caller surfaces either
 * as a visible notice and never applies a stale value — a failed reaction holds the form
 * open rather than accepting an unvetted change.
 */
export async function reactToForm(
  identity: string,
  interactionId: string,
  event: ReactionEvent,
  values: Record<string, unknown>,
  imageSlots: ReadonlySet<string>,
): Promise<FormUpdate> {
  const response = await postJson(
    reactionEndpoint(interactionId),
    { identity, event, values },
    REACTION_DOOR,
  );
  const data = await readData<unknown>(response, 'updating a form');
  const update = formUpdateOf(data, imageSlots);
  if (update === undefined) {
    // The visitor reads only that the form was not updated, so the update that could not be
    // applied is logged here — the refusal stays diagnosable, as a door refusal does.
    console.error(`${REACTION_DOOR.what} returned a malformed form update`, data);
    throw new Error('the reaction door returned a malformed form update');
  }
  return update;
}

/** Answer one pending question of the chat `identity` names. The door verifies the record
 * belongs to this visitor's own conversation before it takes the answer. */
export async function answerQuestion(
  identity: string,
  interactionId: string,
  answer: unknown,
): Promise<void> {
  await postJson(
    `${apiBase()}/questions/${encodeURIComponent(interactionId)}/answer`,
    { identity, answer },
    QUESTION_DOOR,
  );
}

/** Put `emoji` on one message of the chat `identity` names, or take it off. Resolves
 * with the `visitor_id` of the conversation the reaction entered; what stands on the message
 * comes back on the stream, never from this answer. */
export async function reactToMessage(
  identity: string,
  messageId: string,
  emoji: string,
  removed: boolean,
): Promise<string> {
  const response = await postJson(
    `${apiBase()}/messages/${encodeURIComponent(messageId)}/reaction`,
    { identity, emoji, removed },
    MESSAGE_REACTION_DOOR,
  );
  const data = await readData<{ visitor_id?: unknown }>(response, 'reacting to a message');
  if (typeof data.visitor_id !== 'string')
    throw new Error('the reaction door returned no visitor_id');
  return data.visitor_id;
}

/** True when a form submission failed because the form's token no longer resolves
 * — expired, or never this conversation's. Terminal for that one card: retrying
 * the same token can only 404 again, so the card says the form is gone instead of
 * offering a retry. */
export function isFormGone(error: unknown): boolean {
  return error instanceof ChatApiError && error.status === 404;
}

/** Submit one ask-less form card's values through its token door. The door renders
 * the transcript text from the schema it stored server-side; only the chat's name and the
 * values travel. Resubmission is allowed — every call is its own participant message. */
export async function submitForm(
  identity: string,
  token: string,
  values: Record<string, unknown>,
): Promise<void> {
  await postJson(
    `${apiBase()}/forms/${encodeURIComponent(token)}`,
    { identity, values },
    FORM_DOOR,
  );
}

/** Mint a fresh session for this web route — the visitor's "new conversation". A
 * session belongs to one route, so the door is told which; the next message opens
 * a conversation on the new address, and the old transcript is untouched.
 *
 * `entryCode` carries the page URL's `tai_entry` value when it has one: a rotation
 * on a gated route is refused without a live code, exactly as opening the page is.
 * It is omitted from the body when absent, so an ungated route's request is
 * byte-identical to before. */
export async function rotateSession(
  identity: string,
  entryCode: string | null = null,
): Promise<void> {
  const body: { identity: string; entry_code?: string } =
    entryCode === null ? { identity } : { identity, entry_code: entryCode };
  await postJson(`${apiBase()}/session/rotate`, body, ROTATE_DOOR);
}

/** One open transcript stream: `visitorId` names the conversation it streams, and
 * `keepaliveSeconds` is the cadence the door promises a byte at. */
export interface ChatStream {
  readonly response: Response;
  readonly visitorId: string;
  readonly keepaliveSeconds: number;
}

/**
 * Open the transcript stream. Every open gets a distinct URL (see
 * {@link sseOpenToken}) so a reconnect is never coalesced onto the dead
 * connection it is replacing. A non-2xx is raised BEFORE any body is read, so the
 * caller can tell a terminal refusal from a dropped connection.
 */
export async function openChatStream(identity: string, signal: AbortSignal): Promise<ChatStream> {
  const url = `${apiBase()}/stream?identity=${encodeURIComponent(identity)}&_=${sseOpenToken()}`;
  const response = await fetch(url, { headers: { accept: 'text/event-stream' }, signal });
  if (!response.ok) throw await failure(response, STREAM_DOOR);
  const visitorId = response.headers.get('x-tai-visitor-id') ?? '';
  if (visitorId.trim() === '') throw new Error('the stream door named no visitor id');
  const keepaliveSeconds = Number(response.headers.get('x-tai-keepalive-seconds'));
  if (!Number.isInteger(keepaliveSeconds) || keepaliveSeconds <= 0) {
    throw new Error('the stream door named no keepalive cadence');
  }
  return { response, visitorId, keepaliveSeconds };
}
