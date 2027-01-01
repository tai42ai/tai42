import { screen } from '@testing-library/react';
import type userEvent from '@testing-library/user-event';
import type { ReactElement } from 'react';

import type { SentMessage } from '@/api';
import { ChatApp } from '@/app';
import type { WorkingFrame } from '@/frame-reducer';
import type { ChatItem } from '@/transcript-model';
import type { ChatStreamState } from '@/use-chat-stream';

export const TS = new Date().toISOString();

/** The idempotency key shape the door's contract accepts. */
export const CLIENT_MESSAGE_ID = /^[A-Za-z0-9_-]{8,64}$/;

/** The conversation the stream is on, and the one every send of a test enters. */
const VISITOR_ID = 'visitor-1';

/** The message door's answer for a send into the stream's own conversation. */
export function accepted(messageId: string): SentMessage {
  return { messageId, visitorId: VISITOR_ID };
}

export function streamState(overrides: Partial<ChatStreamState> = {}): ChatStreamState {
  return {
    visitorId: VISITOR_ID,
    items: [],
    settled: new Map(),
    reactions: new Map(),
    working: null,
    connected: true,
    backlogLoaded: true,
    error: null,
    disabled: false,
    sessionExpired: false,
    ...overrides,
  };
}

/** A `chat.working` frame as the stream state carries it; each call is a new frame. */
export function working(active: boolean, id = '1-0', ttlSeconds = 10): WorkingFrame {
  return { id, active, ttlSeconds };
}

export function agentSaid(id: string, text: string): ChatItem {
  return {
    kind: 'message',
    id,
    direction: 'out',
    mediumMessageId: null,
    text,
    ts: TS,
    media: null,
    clientMessageId: null,
  };
}

/** The visitor's own message as the transcript replays it. `clientMessageId` is the
 * idempotency key the door echoes back onto the sender's own frame; `null` stands
 * for a message sent without one, which only the entry id can match. */
export function visitorSaid(
  id: string,
  text: string,
  clientMessageId: string | null = null,
): ChatItem {
  return {
    kind: 'message',
    id,
    direction: 'in',
    mediumMessageId: `medium-${id}`,
    text,
    ts: TS,
    media: null,
    clientMessageId,
  };
}

export function agentSentMedia(id: string, options: readonly string[]): ChatItem {
  return {
    kind: 'media',
    id,
    text: 'Here you go',
    media: [{ kind: 'image', url: 'https://example.com/a.png', caption: 'Item A', filename: null }],
    options: options.map((text) => ({ kind: 'reply', text, description: null, id: null })),
    sections: null,
    header: null,
    footer: null,
    location: null,
    wording: null,
    ts: TS,
  };
}

export function agentSentForm(id: string): ChatItem {
  return {
    kind: 'form',
    id,
    text: 'Fill this in',
    schema: { type: 'object', properties: { note: { type: 'string' } } },
    token: 'tok-1',
    media: null,
    location: null,
    formData: null,
    pages: null,
    wording: null,
    ts: TS,
  };
}

export function pendingQuestion(): ChatItem {
  return {
    kind: 'question',
    id: 'q1',
    interactionId: 'int-1',
    question: 'Deploy?',
    answerFormat: 'confirm',
    options: null,
    media: null,
    callbackUrl: null,
    schema: null,
    formData: null,
    pages: null,
    timeoutAt: new Date(Date.now() + 600_000).toISOString(),
    wording: null,
    ts: TS,
  };
}

export function app(): ReactElement {
  return <ChatApp identity="site-alpha" title="Chat" />;
}

export async function send(user: ReturnType<typeof userEvent.setup>, text: string): Promise<void> {
  await user.type(screen.getByLabelText('Message'), text);
  await user.click(screen.getByRole('button', { name: 'Send message' }));
}
