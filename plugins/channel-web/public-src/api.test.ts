import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  answerQuestion,
  ChatApiError,
  isAttachmentGone,
  isSessionMissing,
  isStoreOff,
  openChatStream,
  reactToForm,
  reactToMessage,
  rotateSession,
  sendMessage,
  servedMediaSrc,
  submitForm,
  uploadAttachment,
  visitorMessage,
} from '@/api';
import { mountPageRoot, type RouteReplies } from '@/page-root.test-support';

const MEDIA_ID = 'M'.repeat(43);

const fetchMock = vi.fn();

/** One composed message's idempotency key, in the shape the door's contract
 * accepts (`^[A-Za-z0-9_-]{8,64}$`). */
const KEY = 'c0ffee-cafe_1234';

function reply(status: number, body: unknown): Response {
  return new Response(body === undefined ? '' : JSON.stringify(body), { status });
}

/** The shell the page door serves: `#root` carries the deployment's web-channel
 * mount on `data-api-base`, which every call reads to build its URL. */
function mountShell(apiBase: string): void {
  mountPageRoot({ apiBase });
}

beforeEach(() => {
  mountShell('/api/channels/web');
  vi.stubGlobal('fetch', fetchMock);
  // The door's own wording is logged, never rendered — keep it out of the report.
  vi.spyOn(console, 'error').mockImplementation(() => undefined);
});

afterEach(() => {
  document.body.innerHTML = '';
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  fetchMock.mockReset();
});

/** The message door's answer to an accepted message. */
const ACCEPTED = { message_id: 'msg-1', visitor_id: 'visitor-1' };

const STREAM_HEADERS = { 'x-tai-visitor-id': 'visitor-1', 'x-tai-keepalive-seconds': '15' };

/** The stream door's answer, its headers as given. */
function streamReply(headers: Record<string, string> = STREAM_HEADERS): Response {
  return new Response('', { status: 200, headers });
}

describe('sendMessage', () => {
  it('posts the envelope body and returns the message id and the conversation it entered', async () => {
    fetchMock.mockResolvedValue(reply(200, { data: ACCEPTED }));

    await expect(sendMessage('site-alpha', 'hello', KEY)).resolves.toEqual({
      messageId: 'msg-1',
      visitorId: 'visitor-1',
    });

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/channels/web/messages');
    expect(init.method).toBe('POST');
    // The idempotency key rides the body: the door derives this delivery's
    // provider message id from it, so a re-send of a lost response is deduped
    // rather than delivered twice.
    expect(init.body).toBe(
      JSON.stringify({ identity: 'site-alpha', text: 'hello', client_message_id: KEY }),
    );
  });

  it('carries a tapped reply option id as reply_id when one is passed', async () => {
    fetchMock.mockResolvedValue(reply(200, { data: ACCEPTED }));

    await sendMessage('site-alpha', 'Item A', KEY, 'opt-a');

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.body).toBe(
      JSON.stringify({
        identity: 'site-alpha',
        text: 'Item A',
        client_message_id: KEY,
        reply_id: 'opt-a',
      }),
    );
  });

  it('omits reply_id when none is passed, so a typed message is byte-identical', async () => {
    fetchMock.mockResolvedValue(reply(200, { data: ACCEPTED }));

    await sendMessage('site-alpha', 'typed', KEY, null);

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.body).toBe(
      JSON.stringify({ identity: 'site-alpha', text: 'typed', client_message_id: KEY }),
    );
  });

  it('carries no credential of its own — the session cookie rides the request', async () => {
    fetchMock.mockResolvedValue(reply(200, { data: ACCEPTED }));

    await sendMessage('site-alpha', 'hello', KEY);

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    const headers = init.headers as Record<string, string>;
    expect(Object.keys(headers).map((key) => key.toLowerCase())).toEqual([
      'accept',
      'content-type',
    ]);
  });

  it('surfaces a lost session as a coded error the page can act on', async () => {
    fetchMock.mockResolvedValue(
      reply(401, { error: 'no visitor session', code: 'session_missing' }),
    );

    const error = await sendMessage('site-alpha', 'hi', KEY).catch((err: unknown) => err);

    expect(error).toBeInstanceOf(ChatApiError);
    expect(isSessionMissing(error)).toBe(true);
    expect((error as ChatApiError).message).toMatch(/reload the page/i);
  });

  it.each([
    [404, /no one listening/i],
    [429, /a lot of messages/i],
    [503, /a lot of messages/i],
  ])('turns HTTP %i into plain-language copy', async (status, expected) => {
    fetchMock.mockResolvedValue(reply(status, { error: 'ThreadQueueOverflowError(...)' }));

    const error = await sendMessage('site-alpha', 'hi', KEY).catch((err: unknown) => err);

    expect((error as ChatApiError).message).toMatch(expected);
    expect((error as ChatApiError).message).not.toContain('ThreadQueueOverflow');
  });

  it("never draws the door's own error as the sentence of a rejected body", async () => {
    fetchMock.mockResolvedValue(reply(400, { error: 'message text is blank' }));

    const error = await sendMessage('site-alpha', ' ', KEY).catch((err: unknown) => err);

    expect((error as ChatApiError).message).toBe("That message couldn't be sent.");
  });

  it('names an attachment the door can no longer bind, as a refusal no retry changes', async () => {
    fetchMock.mockResolvedValue(
      reply(400, { error: 'attachment is no longer available', code: 'media_unbindable' }),
    );

    const error = (await sendMessage('site-alpha', 'x', KEY, null, [MEDIA_ID]).catch(
      (err: unknown) => err,
    )) as ChatApiError;

    expect(error.message).toBe(
      'That attachment is no longer available — attach it again to send it.',
    );
    expect(isAttachmentGone(error)).toBe(true);
  });

  it('treats every other refusal as retryable as far as the attachment goes', async () => {
    fetchMock.mockResolvedValue(reply(400, { error: 'message text is blank' }));

    const error = await sendMessage('site-alpha', ' ', KEY).catch((err: unknown) => err);

    expect(isAttachmentGone(error)).toBe(false);
    expect(isAttachmentGone(new Error('network'))).toBe(false);
  });

  it('says a body the door refused at the size cap is too long, not that it failed', async () => {
    // The body cap is checked before any field rule and before any parse, so the
    // same bytes are refused every time: the copy names the one thing that changes
    // the outcome rather than promising a retry that cannot work.
    fetchMock.mockResolvedValue(reply(413, { error: 'request body is too large' }));

    const error = (await sendMessage('site-alpha', 'x'.repeat(99), KEY).catch(
      (err: unknown) => err,
    )) as ChatApiError;

    expect(error.message).toBe('That message is too long to send — try again with a shorter one.');
    expect(error.message).not.toMatch(/something went wrong/i);
  });

  it('never puts the door field-level wording in front of the visitor', async () => {
    const detail = 'invalid request body: text: String should have at most 8000 characters';
    fetchMock.mockResolvedValue(reply(422, { error: detail }));

    const error = (await sendMessage('site-alpha', 'x'.repeat(99), KEY).catch(
      (err: unknown) => err,
    )) as ChatApiError;

    expect(error.message).toBe("That message couldn't be sent.");
    expect(error.message).not.toMatch(/String should have|invalid request body/);
    // Dropped from the transcript, not lost: the raw diagnostic stays in the log.
    expect(vi.mocked(console.error)).toHaveBeenCalledWith(
      'sending a message refused: HTTP 422',
      detail,
    );
  });

  it('refuses a success body that carries no message id', async () => {
    fetchMock.mockResolvedValue(reply(200, { data: {} }));

    await expect(sendMessage('site-alpha', 'hi', KEY)).rejects.toThrow('no message_id');
  });

  it('refuses a success body that names no conversation', async () => {
    fetchMock.mockResolvedValue(reply(200, { data: { message_id: 'msg-1' } }));

    await expect(sendMessage('site-alpha', 'hi', KEY)).rejects.toThrow('no visitor_id');
  });

  it('refuses a success body that is not the platform envelope', async () => {
    fetchMock.mockResolvedValue(new Response('not json', { status: 200 }));

    await expect(sendMessage('site-alpha', 'hi', KEY)).rejects.toThrow('not JSON');
  });

  it('carries attachment ids on the body when the message has attachments', async () => {
    fetchMock.mockResolvedValue(reply(200, { data: ACCEPTED }));

    await sendMessage('site-alpha', 'look', KEY, null, [MEDIA_ID]);

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.body).toBe(
      JSON.stringify({
        identity: 'site-alpha',
        text: 'look',
        client_message_id: KEY,
        attachment_ids: [MEDIA_ID],
      }),
    );
  });

  it('omits attachment_ids when none are passed, so a plain message is unchanged', async () => {
    fetchMock.mockResolvedValue(reply(200, { data: ACCEPTED }));

    await sendMessage('site-alpha', 'plain', KEY, null, []);

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.body).toBe(
      JSON.stringify({ identity: 'site-alpha', text: 'plain', client_message_id: KEY }),
    );
  });
});

describe('uploadAttachment', () => {
  function uploaded(overrides: Record<string, unknown> = {}): Response {
    return reply(200, {
      data: {
        media_id: MEDIA_ID,
        kind: 'image',
        mime: 'image/png',
        size: 2048,
        filename: null,
        url: `/api/interactions/media/${MEDIA_ID}`,
        ...overrides,
      },
    });
  }

  function png(): File {
    return new File(['x'], 'photo.png', { type: 'image/png' });
  }

  it('posts the file as multipart on the chat its path names and returns the door record', async () => {
    fetchMock.mockResolvedValue(uploaded());

    const record = await uploadAttachment('site/alpha', png(), new AbortController().signal);

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/channels/web/uploads/site%2Falpha');
    expect(init.method).toBe('POST');
    expect(init.body).toBeInstanceOf(FormData);
    const form = init.body as FormData;
    expect([...form.keys()]).toEqual(['file']);
    expect(form.get('file')).toBeInstanceOf(File);
    // No content-type header: the browser writes the multipart boundary itself.
    const headers = init.headers as Record<string, string>;
    expect(Object.keys(headers).map((key) => key.toLowerCase())).toEqual(['accept']);
    expect(record).toEqual({
      media_id: MEDIA_ID,
      kind: 'image',
      mime: 'image/png',
      size: 2048,
      filename: null,
      url: `/api/interactions/media/${MEDIA_ID}`,
    });
  });

  it('carries a sanitised document filename through unchanged', async () => {
    fetchMock.mockResolvedValue(
      uploaded({ kind: 'document', mime: 'application/pdf', filename: 'report.pdf' }),
    );

    const record = await uploadAttachment('site-alpha', png(), new AbortController().signal);

    expect(record.filename).toBe('report.pdf');
  });

  it('surfaces a disallowed type as a coded error the tray can map', async () => {
    fetchMock.mockResolvedValue(
      reply(415, { error: 'attachment type is not supported', code: 'media_type_not_allowed' }),
    );

    const error = await uploadAttachment('site-alpha', png(), new AbortController().signal).catch(
      (err: unknown) => err,
    );

    expect(error).toBeInstanceOf(ChatApiError);
    expect((error as ChatApiError).status).toBe(415);
    expect((error as ChatApiError).code).toBe('media_type_not_allowed');
  });

  it('refuses a success body missing a required field', async () => {
    fetchMock.mockResolvedValue(uploaded({ media_id: undefined }));

    await expect(
      uploadAttachment('site-alpha', png(), new AbortController().signal),
    ).rejects.toThrow('no media_id');
  });

  it('refuses a success body whose size is not a number', async () => {
    fetchMock.mockResolvedValue(uploaded({ size: 'big' }));

    await expect(
      uploadAttachment('site-alpha', png(), new AbortController().signal),
    ).rejects.toThrow('no size');
  });
});

describe('submitForm', () => {
  it("posts the chat's name and the values to the form's token, escaping it in the path", async () => {
    fetchMock.mockResolvedValue(reply(200, { data: ACCEPTED }));

    await submitForm('site-alpha', 'a/b', { note: 'hi' });

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/channels/web/forms/a%2Fb');
    expect(init.body).toBe(JSON.stringify({ identity: 'site-alpha', values: { note: 'hi' } }));
  });
});

describe('reactToMessage', () => {
  it('posts the emoji to the message, escaping its id in the path, and returns the conversation it entered', async () => {
    fetchMock.mockResolvedValue(reply(200, { data: { reacted: true, visitor_id: 'visitor-1' } }));

    await expect(reactToMessage('site-alpha', 'a/b', '👍', true)).resolves.toBe('visitor-1');

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/channels/web/messages/a%2Fb/reaction');
    expect(init.method).toBe('POST');
    expect(init.body).toBe(JSON.stringify({ identity: 'site-alpha', emoji: '👍', removed: true }));
  });

  it('refuses a success body that names no conversation', async () => {
    fetchMock.mockResolvedValue(reply(200, { data: { reacted: true } }));

    await expect(reactToMessage('site-alpha', 'm1', '👍', false)).rejects.toThrow('no visitor_id');
  });

  it.each([
    [404, "This chat isn't available — there's no one listening on the other end."],
    [422, "That request couldn't be sent."],
    [503, "I'm getting a lot of messages right now — give me a minute and send that again."],
  ])('words HTTP %i for the visitor', async (status, sentence) => {
    fetchMock.mockResolvedValue(reply(status, { error: 'ReactionRateLimitedError(...)' }));

    const error = await reactToMessage('site-alpha', 'm1', '👍', false).catch(
      (err: unknown) => err,
    );

    expect((error as ChatApiError).message).toBe(sentence);
  });

  it("draws the route's own sentence and its own name for a request", async () => {
    mountShellWithWords({ not_sent: '{subject}: no.', subject_request: 'This' });
    fetchMock.mockResolvedValue(reply(400, { error: 'invalid' }));

    const error = await reactToMessage('site-alpha', 'm1', '👍', false).catch(
      (err: unknown) => err,
    );

    expect((error as ChatApiError).message).toBe('This: no.');
  });
});

describe('servedMediaSrc', () => {
  const REFERENCE = `/api/interactions/media/${MEDIA_ID}`;

  function mountRootedShell(deploymentRoot: string): void {
    mountShell('/api/channels/web');
    const root = document.getElementById('root');
    if (root !== null) root.dataset.deploymentRoot = deploymentRoot;
  }

  it("draws a served reference as it is at the host's root", () => {
    mountRootedShell('');

    expect(servedMediaSrc(REFERENCE)).toBe(REFERENCE);
  });

  it('draws a served reference under the path the deployment is mounted at', () => {
    mountRootedShell('/platform');

    expect(servedMediaSrc(REFERENCE)).toBe(`/platform${REFERENCE}`);
  });

  it('leaves an absolute address and a data: preview as they are', () => {
    mountRootedShell('/platform');

    expect(servedMediaSrc('https://example.com/a.png')).toBe('https://example.com/a.png');
    expect(servedMediaSrc('data:image/png;base64,AA==')).toBe('data:image/png;base64,AA==');
  });

  it('refuses a shell that carries no deployment root', () => {
    expect(() => servedMediaSrc(REFERENCE)).toThrow(/data-deployment-root/);
  });
});

describe('answerQuestion', () => {
  it('posts the answer to the interaction, escaping the id in the path', async () => {
    fetchMock.mockResolvedValue(reply(200, { data: { status: 'answered' } }));

    await answerQuestion('site-alpha', 'a/b', true);

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/channels/web/questions/a%2Fb/answer');
    expect(init.body).toBe(JSON.stringify({ identity: 'site-alpha', answer: true }));
  });

  it('names the end a lost answer met by its code, never the door text', async () => {
    fetchMock.mockResolvedValueOnce(
      reply(409, { error: 'that question was closed', code: 'question_closed' }),
    );
    const closed = await answerQuestion('site-alpha', 'int-1', true).catch((err: unknown) => err);
    expect((closed as ChatApiError).message).toBe(
      'This question is closed and takes no more answers.',
    );

    fetchMock.mockResolvedValueOnce(
      reply(409, { error: 'that question was already answered', code: 'already_answered' }),
    );
    const answered = await answerQuestion('site-alpha', 'int-1', true).catch((err: unknown) => err);
    expect((answered as ChatApiError).message).toBe('This interaction has already been answered.');
  });

  it('names an expired question by its code, never the door text', async () => {
    fetchMock.mockResolvedValueOnce(
      reply(409, { error: 'that question expired', code: 'question_expired' }),
    );
    const expired = await answerQuestion('site-alpha', 'int-1', true).catch((err: unknown) => err);
    expect((expired as ChatApiError).message).toBe('That question expired.');
  });

  it("names a gone question by the question doors' not-found code, not as a missing chat", async () => {
    fetchMock.mockResolvedValueOnce(
      reply(404, {
        error: 'question not found',
        code: 'question_gone',
      }),
    );
    const gone = await answerQuestion('site-alpha', 'int-1', true).catch((err: unknown) => err);
    expect((gone as ChatApiError).message).toBe('This question is no longer available.');
  });

  it('names the answer, not a message, when the door refuses the value', async () => {
    fetchMock.mockResolvedValue(reply(422, { error: 'answer must be a finite number' }));

    await expect(answerQuestion('site-alpha', 'int-1', Infinity)).rejects.toThrow(
      "That answer couldn't be sent.",
    );
  });
});

describe('rotateSession', () => {
  it('posts the web route the fresh session is minted for', async () => {
    // A session belongs to one route, and this door mints without reading a URL —
    // so the route it serves has to be in the body.
    fetchMock.mockResolvedValue(reply(200, { data: { status: 'rotated' } }));

    await rotateSession('site-alpha');

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/channels/web/session/rotate');
    expect(init.body).toBe(JSON.stringify({ identity: 'site-alpha' }));
  });

  it('carries the entry code in the body when the page URL has one', async () => {
    // A rotation on a gated route re-presents the URL's `tai_entry`, so the fresh
    // session is admitted exactly as opening the page was.
    fetchMock.mockResolvedValue(reply(200, { data: { status: 'rotated' } }));

    await rotateSession('site-alpha', 'code-xyz');

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.body).toBe(JSON.stringify({ identity: 'site-alpha', entry_code: 'code-xyz' }));
  });

  it('omits the entry code when there is none, leaving the body unchanged', async () => {
    fetchMock.mockResolvedValue(reply(200, { data: { status: 'rotated' } }));

    await rotateSession('site-alpha', null);

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.body).toBe(JSON.stringify({ identity: 'site-alpha' }));
  });

  it('surfaces a refusal', async () => {
    fetchMock.mockResolvedValue(reply(403, { error: 'cross-origin request refused' }));

    // The only 403 the doors this page FETCHES emit is an origin mismatch (the
    // mint guard's `not_a_navigation` answers the chat-page navigation, never a
    // fetch from this bundle). A reload cannot change the origin, so the copy must
    // not send the visitor after that fix.
    const error = await rotateSession('site-alpha').catch((err: unknown) => err);

    expect((error as ChatApiError).message).toBe('This chat only works on the site it belongs to.');
    expect((error as ChatApiError).message).not.toMatch(/reload|stale/i);
  });
});

describe('openChatStream', () => {
  it('gives every open a distinct URL', async () => {
    fetchMock.mockResolvedValue(streamReply());
    const signal = new AbortController().signal;

    await openChatStream('site-alpha', signal);
    await openChatStream('site-alpha', signal);

    const first = fetchMock.mock.calls[0]?.[0] as string;
    const second = fetchMock.mock.calls[1]?.[0] as string;
    expect(first).toContain('/api/channels/web/stream?identity=site-alpha&_=');
    expect(first).not.toBe(second);
  });

  it('returns the conversation and the keepalive cadence the door named', async () => {
    const answer = streamReply();
    fetchMock.mockResolvedValue(answer);

    await expect(openChatStream('site-alpha', new AbortController().signal)).resolves.toEqual({
      response: answer,
      visitorId: 'visitor-1',
      keepaliveSeconds: 15,
    });
  });

  it.each([undefined, ' '])('refuses a stream that names no conversation (%j)', async (value) => {
    const { 'x-tai-visitor-id': _named, ...rest } = STREAM_HEADERS;
    fetchMock.mockResolvedValue(
      streamReply(value === undefined ? rest : { ...rest, 'x-tai-visitor-id': value }),
    );

    await expect(openChatStream('site-alpha', new AbortController().signal)).rejects.toThrow(
      'the stream door named no visitor id',
    );
  });

  it.each([undefined, '0', '1.5', 'soon'])(
    'refuses a stream that names no usable keepalive cadence (%j)',
    async (value) => {
      const { 'x-tai-keepalive-seconds': _named, ...rest } = STREAM_HEADERS;
      fetchMock.mockResolvedValue(
        streamReply(value === undefined ? rest : { ...rest, 'x-tai-keepalive-seconds': value }),
      );

      await expect(openChatStream('site-alpha', new AbortController().signal)).rejects.toThrow(
        'the stream door named no keepalive cadence',
      );
    },
  );

  it('flags an unconfigured store as terminal', async () => {
    fetchMock.mockResolvedValue(
      reply(501, { error: 'store off', code: 'web_transcript_store_off' }),
    );

    const error = await openChatStream('site-alpha', new AbortController().signal).catch(
      (err: unknown) => err,
    );

    expect(isStoreOff(error)).toBe(true);
  });

  it('falls back to generic copy when the failure body is not an envelope', async () => {
    fetchMock.mockResolvedValue(new Response('<html>gateway</html>', { status: 502 }));

    const error = await openChatStream('site-alpha', new AbortController().signal).catch(
      (err: unknown) => err,
    );

    expect((error as ChatApiError).message).toMatch(/something went wrong/i);
    expect((error as ChatApiError).code).toBeNull();
  });
});

describe('API base derivation', () => {
  it('addresses the doors under the mount the shell was served at, not the default', async () => {
    // A deployment that remapped the web channel serves a shell whose
    // data-api-base is the actual mount; every call must follow it.
    mountShell('/api/channels/relay');
    fetchMock.mockResolvedValue(reply(200, { data: ACCEPTED }));

    await sendMessage('site-alpha', 'hello', KEY);

    const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/channels/relay/messages');
  });

  it('carries the remapped mount into every door, not just the message door', async () => {
    mountShell('/api/channels/relay');
    fetchMock.mockResolvedValue(streamReply());

    await rotateSession('site-alpha');
    await openChatStream('site-alpha', new AbortController().signal);
    await answerQuestion('site-alpha', 'int-1', true);

    const urls = fetchMock.mock.calls.map((call) => call[0] as string);
    expect(urls[0]).toBe('/api/channels/relay/session/rotate');
    expect(urls[1]).toContain('/api/channels/relay/stream?identity=site-alpha&_=');
    expect(urls[2]).toBe('/api/channels/relay/questions/int-1/answer');
  });

  it('throws loudly rather than calling a default base when the shell carries none', async () => {
    // No silent fall back to the default mount: a shell with no data-api-base is a
    // build/serve fault the page must surface, not paper over.
    mountPageRoot();

    await expect(sendMessage('site-alpha', 'hi', KEY)).rejects.toThrow(/no data-api-base/);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

/** The shell of a route that sets the texts `own`. */
function mountShellWithWords(own: RouteReplies): void {
  mountPageRoot({ apiBase: '/api/channels/web' }, own);
}

describe("the route's refusal words", () => {
  it('draws each status from its own member', async () => {
    mountShellWithWords({
      session_ended: 'Session over.',
      wrong_site: 'Wrong site.',
      not_listening: 'Nobody here.',
      busy: 'Hold on.',
      not_switched_on: 'Off.',
      failed: 'Broken.',
    });
    const cases: [number, string][] = [
      [401, 'Session over.'],
      [403, 'Wrong site.'],
      [404, 'Nobody here.'],
      [429, 'Hold on.'],
      [503, 'Hold on.'],
      [501, 'Off.'],
      [500, 'Broken.'],
    ];
    for (const [status, expected] of cases) {
      fetchMock.mockResolvedValueOnce(reply(status, { error: 'internal detail' }));
      const error = await sendMessage('site-alpha', 'hi', KEY).catch((err: unknown) => err);
      expect((error as ChatApiError).message).toBe(expected);
    }
  });

  it('fills {subject} with the door subject the route set', async () => {
    mountShellWithWords({
      too_long: '{subject} is over the limit.',
      not_sent: '{subject} was refused.',
      subject_message: 'Your note',
      subject_answer: 'Your reply',
    });

    fetchMock.mockResolvedValueOnce(reply(413, { error: 'body too large' }));
    const tooLong = await sendMessage('site-alpha', 'hi', KEY).catch((err: unknown) => err);
    expect((tooLong as ChatApiError).message).toBe('Your note is over the limit.');

    fetchMock.mockResolvedValueOnce(reply(422, { error: 'answer must be a finite number' }));
    const refused = await answerQuestion('site-alpha', 'int-1', Infinity).catch(
      (err: unknown) => err,
    );
    expect((refused as ChatApiError).message).toBe('Your reply was refused.');
  });

  it("draws a lost answer's end from its own member", async () => {
    mountShellWithWords({ question_closed: 'Closed by the agent.' });

    fetchMock.mockResolvedValueOnce(
      reply(409, { error: 'that question was closed', code: 'question_closed' }),
    );
    const closed = await answerQuestion('site-alpha', 'int-1', true).catch((err: unknown) => err);
    expect((closed as ChatApiError).message).toBe('Closed by the agent.');
  });

  it('draws an expired and a gone question from their own members', async () => {
    mountShellWithWords({
      question_expired: 'Too late now.',
      question_unavailable: 'Not open any more.',
    });

    fetchMock.mockResolvedValueOnce(
      reply(409, { error: 'that question expired', code: 'question_expired' }),
    );
    const expired = await answerQuestion('site-alpha', 'int-1', true).catch((err: unknown) => err);
    expect((expired as ChatApiError).message).toBe('Too late now.');

    fetchMock.mockResolvedValueOnce(
      reply(404, { error: 'question not found', code: 'question_gone' }),
    );
    const gone = await answerQuestion('site-alpha', 'int-1', true).catch((err: unknown) => err);
    expect((gone as ChatApiError).message).toBe('Not open any more.');
  });

  it('draws the attachment and entry-gate codes from their members', async () => {
    mountShellWithWords({
      attachment_gone: 'Attach it again.',
      entry_refused: 'Use your link.',
    });

    fetchMock.mockResolvedValueOnce(reply(400, { error: 'gone', code: 'media_unbindable' }));
    const gone = await sendMessage('site-alpha', 'hi', KEY).catch((err: unknown) => err);
    expect((gone as ChatApiError).message).toBe('Attach it again.');

    fetchMock.mockResolvedValueOnce(reply(403, { error: 'entry refused', code: 'entry_refused' }));
    const refused = await rotateSession('site-alpha').catch((err: unknown) => err);
    expect((refused as ChatApiError).message).toBe('Use your link.');
  });

  it("fills {reason} with the answer door's reason and carries the reason on the error", async () => {
    mountShellWithWords({
      answer_rejected: 'Not taken: {reason}',
      answer_rejected_final: 'Closed now.',
    });

    fetchMock.mockResolvedValueOnce(
      reply(400, { error: 'pick a date', code: 'answer_refused', reason: 'pick a date' }),
    );
    const refused = await answerQuestion('site-alpha', 'int-1', 'x').catch((err: unknown) => err);
    expect((refused as ChatApiError).message).toBe('Not taken: pick a date');
    expect((refused as ChatApiError).reason).toBe('pick a date');
    expect((refused as ChatApiError).code).toBe('answer_refused');

    fetchMock.mockResolvedValueOnce(
      reply(400, {
        error: 'that question can no longer be answered',
        code: 'answer_retries_spent',
        reason: "The answer wasn't accepted.",
      }),
    );
    const spent = await answerQuestion('site-alpha', 'int-1', 'x').catch((err: unknown) => err);
    expect((spent as ChatApiError).message).toBe('Closed now.');
  });

  it("draws the built-in texts when the route set none, never the door's error", async () => {
    fetchMock.mockResolvedValueOnce(
      reply(400, {
        error: "The answer wasn't in the expected format.",
        code: 'answer_refused',
        reason: "The answer wasn't in the expected format.",
      }),
    );
    const refused = await answerQuestion('site-alpha', 'int-1', 'x').catch((err: unknown) => err);
    expect((refused as ChatApiError).message).toBe(
      "Sorry, that didn't match what the question expects. The answer wasn't in the expected format. Please try again.",
    );

    fetchMock.mockResolvedValueOnce(
      reply(400, {
        error: 'that question can no longer be answered',
        code: 'answer_retries_spent',
        reason: "The answer wasn't accepted.",
      }),
    );
    const spent = await answerQuestion('site-alpha', 'int-1', 'x').catch((err: unknown) => err);
    expect((spent as ChatApiError).message).toBe(
      "Sorry, that answer wasn't accepted and this question is now closed. The answer wasn't accepted.",
    );

    fetchMock.mockResolvedValueOnce(reply(403, { error: 'entry refused', code: 'entry_refused' }));
    const gated = await rotateSession('site-alpha').catch((err: unknown) => err);
    expect((gated as ChatApiError).message).toBe(
      'This chat is private. Open it from the link you were given.',
    );
  });
});

describe('a door that is not reached', () => {
  it.each([
    [{}, 'Network error, please try again.'],
    [{ network_error: 'No line.' }, 'No line.'],
  ])('says so, with the route %j', async (own, said) => {
    mountShellWithWords(own);
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'));

    const error = await sendMessage('site-alpha', 'hi', KEY).catch((err: unknown) => err);

    expect(visitorMessage(error)).toBe(said);
  });

  it('leaves an aborted upload its abort', async () => {
    const controller = new AbortController();
    controller.abort();
    const abort = new DOMException('aborted', 'AbortError');
    fetchMock.mockRejectedValue(abort);

    await expect(
      uploadAttachment('site-alpha', new File(['x'], 'a.txt'), controller.signal),
    ).rejects.toBe(abort);
  });
});

describe('visitorMessage', () => {
  it('says the general text for a fault that carries none, and logs the fault', () => {
    mountShellWithWords({ failed: 'Broken.' });
    const fault = new Error('the message door returned no message_id');

    expect(visitorMessage(fault)).toBe('Broken.');
    expect(vi.mocked(console.error)).toHaveBeenCalledWith('a call of the chat page failed', fault);
  });
});

describe("the question doors' refusals", () => {
  const SESSION_ENDED = 'Your chat session ended — reload the page to start a new one.';
  const FAILED = "Something went wrong — that didn't get through. Try again.";

  /** What the visitor reads for one refusal of a door. */
  async function sentence(
    call: () => Promise<unknown>,
    status: number,
    body: Record<string, string>,
  ): Promise<{ message: string; reason: string | null }> {
    fetchMock.mockResolvedValueOnce(reply(status, body));
    const error = (await call().catch((err: unknown) => err)) as ChatApiError;
    return { message: error.message, reason: error.reason };
  }

  it.each([
    [
      400,
      { code: 'answer_refused', reason: 'too short' },
      "Sorry, that didn't match what the question expects. too short Please try again.",
    ],
    [
      400,
      { code: 'answer_retries_spent', reason: "The answer wasn't accepted." },
      "Sorry, that answer wasn't accepted and this question is now closed. The answer wasn't accepted.",
    ],
    [401, { code: 'session_missing' }, SESSION_ENDED],
    [404, { code: 'question_gone' }, 'This question is no longer available.'],
    [409, { code: 'already_answered' }, 'This interaction has already been answered.'],
    [409, { code: 'question_closed' }, 'This question is closed and takes no more answers.'],
    [409, { code: 'question_expired' }, 'That question expired.'],
    [413, {}, 'That answer is too long to send — try again with a shorter one.'],
    [422, {}, "That answer couldn't be sent."],
    [500, {}, FAILED],
    [501, { code: 'web_transcript_store_off' }, 'Chat is not switched on for this deployment.'],
  ])('says the end of an answer refused %i %j', async (status, envelope, message) => {
    const said = await sentence(() => answerQuestion('site-alpha', 'int-1', 'x'), status, {
      error: 'raw door text',
      ...envelope,
    });

    expect(said.message).toBe(message);
  });

  it.each([
    [400, { reason: 'qty is odd' }, "That form couldn't be sent.", 'qty is odd'],
    [401, { code: 'session_missing' }, SESSION_ENDED, null],
    [404, { code: 'question_gone' }, 'This question is no longer available.', null],
    [413, {}, 'That form is too long to send — try again with a shorter one.', null],
    [422, {}, "That form couldn't be sent.", null],
    [500, {}, FAILED, null],
  ])('says the end of a reaction refused %i %j', async (status, envelope, message, reason) => {
    mountPageRoot({
      apiBase: '/api/channels/web',
      reactionEndpoint: '/react/{interaction_id}',
    });
    const react = (): Promise<unknown> =>
      reactToForm('site-alpha', 'int-1', { kind: 'field_changed', field: 'qty' }, {}, new Set());

    const said = await sentence(react, status, { error: 'raw door text', ...envelope });

    expect(said).toEqual({ message, reason });
  });
});

describe('reactToForm', () => {
  it("posts the chat's name, the event and the values to the reaction door", async () => {
    mountPageRoot({
      apiBase: '/api/channels/web',
      reactionEndpoint: '/react/{interaction_id}',
    });
    fetchMock.mockResolvedValue(reply(200, { data: {} }));
    const event = { kind: 'field_changed', field: 'qty' } as const;

    await reactToForm('site-alpha', 'a/b', event, { qty: 2 }, new Set());

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/react/a%2Fb');
    expect(init.body).toBe(JSON.stringify({ identity: 'site-alpha', event, values: { qty: 2 } }));
  });

  it('logs the cause of a malformed form update before it throws', async () => {
    mountPageRoot({
      apiBase: '/api/channels/web',
      reactionEndpoint: '/react/{interaction_id}',
    });
    const update = { values: 'not-an-object' };
    fetchMock.mockResolvedValue(reply(200, { data: update }));

    await expect(
      reactToForm('site-alpha', 'int-1', { kind: 'field_changed', field: 'qty' }, {}, new Set()),
    ).rejects.toThrow('the reaction door returned a malformed form update');
    expect(vi.mocked(console.error)).toHaveBeenCalledWith(
      'updating a form returned a malformed form update',
      update,
    );
  });
  it("names a reaction for a question no longer open by the question doors' not-found code", async () => {
    mountPageRoot({
      apiBase: '/api/channels/web',
      reactionEndpoint: '/react/{interaction_id}',
    });
    fetchMock.mockResolvedValueOnce(
      reply(404, { error: 'question not found', code: 'question_gone' }),
    );

    const gone = await reactToForm(
      'site-alpha',
      'int-1',
      { kind: 'field_changed', field: 'qty' },
      {},
      new Set(),
    ).catch((err: unknown) => err);

    expect(gone).toBeInstanceOf(ChatApiError);
    expect((gone as ChatApiError).message).toBe('This question is no longer available.');
    expect((gone as ChatApiError).reason).toBeNull();
  });
});
