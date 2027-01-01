import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { app, send } from '@/app.test-support';
import {
  BACKLOG_DONE,
  frame,
  HELLO,
  KEEPALIVE_SECONDS,
  named,
  open,
  TS,
} from '@/stream-driver.test-support';

const api = vi.hoisted(() => ({
  openChatStream: vi.fn(),
  reactToMessage: vi.fn(),
  sendMessage: vi.fn(),
}));

vi.mock('@/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api')>()),
  ...api,
}));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  api.openChatStream.mockReset();
  api.reactToMessage.mockReset();
  api.sendMessage.mockReset();
});

const REPLY = frame('chat.message', { id: 'm9', direction: 'out', text: 'the reply', ts: TS });

describe('the conversation a send enters', () => {
  it('is followed when it is not the one the stream is on', async () => {
    const user = userEvent.setup();
    api.sendMessage.mockResolvedValue({ messageId: 'm2', visitorId: 'v2' });
    api.openChatStream
      .mockResolvedValueOnce(named(open(BACKLOG_DONE).response, 'v1'))
      .mockImplementation(async () => {
        const [, text, key] = api.sendMessage.mock.calls[0] as [string, string, string];
        const said = { id: 'm2', direction: 'in', text, ts: TS, client_message_id: key };
        return named(open(frame('chat.message', said), REPLY, BACKLOG_DONE).response, 'v2');
      });
    render(app());
    expect(await screen.findByText('Start the conversation')).toBeInTheDocument();

    await send(user, 'hello');

    expect(await screen.findByText('the reply')).toBeInTheDocument();
    expect(screen.getAllByText('hello')).toHaveLength(1);
    expect(api.openChatStream).toHaveBeenCalledTimes(2);
  });

  it('reopens nothing when it is the one the stream is on', async () => {
    const user = userEvent.setup();
    api.sendMessage.mockResolvedValue({ messageId: 'm2', visitorId: 'v1' });
    api.openChatStream.mockResolvedValue(named(open(BACKLOG_DONE).response, 'v1'));
    render(app());
    expect(await screen.findByText('Start the conversation')).toBeInTheDocument();

    await send(user, 'hello');

    expect(await screen.findByLabelText('Sent')).toBeInTheDocument();
    expect(api.openChatStream).toHaveBeenCalledTimes(1);
  });
});

describe('the conversation a reaction enters', () => {
  async function tap(user: ReturnType<typeof userEvent.setup>): Promise<void> {
    await user.click(await screen.findByRole('button', { name: 'React' }));
    await user.click(screen.getByRole('button', { name: '👍' }));
  }

  it('is followed when it is not the one the stream is on', async () => {
    const user = userEvent.setup();
    api.reactToMessage.mockResolvedValue('v2');
    api.openChatStream
      .mockResolvedValueOnce(named(open(HELLO, BACKLOG_DONE).response, 'v1'))
      .mockResolvedValue(named(open(REPLY, BACKLOG_DONE).response, 'v2'));
    render(app());

    await tap(user);

    expect(await screen.findByText('the reply')).toBeInTheDocument();
    expect(screen.queryByText('hi')).not.toBeInTheDocument();
    expect(api.openChatStream).toHaveBeenCalledTimes(2);
  });

  it('reopens nothing when it is the one the stream is on', async () => {
    const user = userEvent.setup();
    api.reactToMessage.mockResolvedValue('v1');
    api.openChatStream.mockResolvedValue(named(open(HELLO, BACKLOG_DONE).response, 'v1'));
    render(app());

    await tap(user);

    expect(api.reactToMessage).toHaveBeenCalledTimes(1);
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'React' })).not.toHaveAttribute('aria-disabled');
    });
    expect(screen.getByText('hi')).toBeInTheDocument();
    expect(api.openChatStream).toHaveBeenCalledTimes(1);
  });
});

describe('a stream that falls silent without an end', () => {
  async function pass(ms: number): Promise<void> {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  }

  it('says it is reconnecting, then shows the reply that was missed', async () => {
    vi.useFakeTimers();
    vi.spyOn(Math, 'random').mockReturnValue(0.5);
    api.openChatStream
      .mockResolvedValueOnce(open(HELLO, BACKLOG_DONE))
      .mockResolvedValue(open(HELLO, REPLY, BACKLOG_DONE));
    render(app());
    await pass(0);
    expect(screen.getByText('hi')).toBeInTheDocument();
    expect(screen.queryByText('Reconnecting…')).not.toBeInTheDocument();

    await pass(3 * KEEPALIVE_SECONDS * 1000);
    expect(screen.getByText('Reconnecting…')).toBeInTheDocument();

    await pass(750);
    expect(screen.getByText('the reply')).toBeInTheDocument();
    expect(screen.queryByText('Reconnecting…')).not.toBeInTheDocument();
  });
});
