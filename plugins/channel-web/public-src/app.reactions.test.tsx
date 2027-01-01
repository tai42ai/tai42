import { act, cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ChatApiError } from '@/api';
import {
  agentSaid,
  agentSentForm,
  agentSentMedia,
  app,
  pendingQuestion,
  streamState,
  TS,
  visitorSaid,
} from '@/app.test-support';
import type { ChatItem } from '@/transcript-model';

const api = vi.hoisted(() => ({ reactToMessage: vi.fn(), rotateSession: vi.fn() }));

vi.mock('@/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api')>()),
  ...api,
}));

const stream = vi.hoisted((): { state: unknown } => ({ state: null }));

vi.mock('@/use-chat-stream', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/use-chat-stream')>()),
  useChatStream: () => stream.state,
}));

beforeEach(() => {
  api.reactToMessage.mockResolvedValue(streamState().visitorId);
  api.rotateSession.mockResolvedValue(undefined);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const ENDED = new ChatApiError('That session is over.', 401, 'session_missing');

describe('reactions on the page', () => {
  it.each<[string, ChatItem]>([
    ['message', agentSaid('m1', 'hi')],
    ['card', agentSentMedia('m1', ['See all'])],
    ['form', agentSentForm('m1')],
    ['question', { ...pendingQuestion(), id: 'm1' }],
  ])("puts an emoji on the agent's %s by its entry id", async (_kind, item) => {
    const user = userEvent.setup();
    stream.state = streamState({ items: [item] });
    render(app());

    await user.click(screen.getByRole('button', { name: 'React' }));
    await user.click(screen.getByRole('button', { name: '👍' }));

    expect(api.reactToMessage).toHaveBeenCalledExactlyOnceWith('site-alpha', 'm1', '👍', false);
  });

  it("offers nothing on the visitor's own message or an unavailable entry", () => {
    stream.state = streamState({
      items: [visitorSaid('m1', 'hello'), { kind: 'unavailable', id: 'u1', ts: TS }],
    });
    render(app());

    expect(screen.queryByRole('button', { name: 'React' })).not.toBeInTheDocument();
  });

  it("shows each side's emoji under the message it was sent, and none of a message not held", () => {
    stream.state = streamState({
      items: [agentSaid('m1', 'hi'), visitorSaid('m2', 'hello')],
      reactions: new Map([
        ['m1', { in: ['👍'], out: ['😮'] }],
        ['medium-m2', { in: ['😢'], out: ['🙏'] }],
        ['elsewhere', { in: ['😂'], out: ['😂'] }],
      ]),
    });
    render(app());

    const own = screen.getByRole('button', { name: 'Remove your reaction 👍' });
    expect(own.closest('.tcw-group')).toHaveTextContent('hi');
    const received = screen.getByRole('img', { name: 'Reaction 🙏' });
    expect(received.closest('.tcw-group')).toHaveTextContent('hello');
    for (const emoji of ['😮', '😢', '😂']) {
      expect(screen.queryByText(emoji)).not.toBeInTheDocument();
    }
  });

  it('ends the conversation when the door reports the session is gone', async () => {
    const user = userEvent.setup();
    api.reactToMessage.mockRejectedValueOnce(ENDED);
    stream.state = streamState({
      items: [agentSaid('m1', 'hi')],
      reactions: new Map([['m1', { in: ['👍'], out: [] }]]),
    });
    render(app());

    await user.click(screen.getByRole('button', { name: 'Remove your reaction 👍' }));

    expect(await screen.findByText(/reload the page to start a new one/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'React' })).not.toBeInTheDocument();
    expect(screen.getByRole('img', { name: 'Reaction 👍' })).toBeInTheDocument();
  });

  it('keeps a refusal from the old conversation from killing the fresh one', async () => {
    const user = userEvent.setup();
    let refuse = (_error: Error): void => undefined;
    api.reactToMessage.mockReturnValue(
      new Promise<void>((_resolve, reject) => {
        refuse = reject;
      }),
    );
    stream.state = streamState({ items: [agentSaid('m1', 'hi')] });
    render(app());
    await user.click(screen.getByRole('button', { name: 'React' }));
    await user.click(screen.getByRole('button', { name: '👍' }));

    stream.state = streamState();
    await user.click(screen.getByRole('button', { name: 'New conversation' }));
    await user.click(screen.getByRole('button', { name: 'Start new' }));
    expect(await screen.findByText('Start the conversation')).toBeInTheDocument();
    await act(async () => {
      refuse(ENDED);
    });

    expect(screen.queryByText('That session is over.')).not.toBeInTheDocument();
    expect(screen.getByLabelText('Message')).toBeEnabled();
  });
});
