import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ChatApiError, type SentMessage } from '@/api';
import {
  accepted,
  agentSaid,
  agentSentMedia,
  app,
  pendingQuestion,
  send,
  streamState,
  working,
} from '@/app.test-support';

const api = vi.hoisted(() => ({
  sendMessage: vi.fn(),
  answerQuestion: vi.fn(),
  rotateSession: vi.fn(),
  submitForm: vi.fn(),
}));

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
  stream.state = streamState();
  api.sendMessage.mockResolvedValue(accepted('msg-1'));
  api.answerQuestion.mockResolvedValue(undefined);
  api.rotateSession.mockResolvedValue(undefined);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe('typing indicator', () => {
  const BUBBLE = 'Typing a reply';

  it('shows while the server says the agent is working and hides on its stop frame', () => {
    const { rerender } = render(app());
    expect(screen.queryByLabelText(BUBBLE)).not.toBeInTheDocument();

    stream.state = streamState({ working: working(true) });
    rerender(app());
    expect(screen.getByLabelText(BUBBLE)).toBeInTheDocument();

    stream.state = streamState({ working: working(false, '2-0') });
    rerender(app());
    expect(screen.queryByLabelText(BUBBLE)).not.toBeInTheDocument();
  });

  it('stays through an agent message while the work goes on', () => {
    const { rerender } = render(app());
    const active = working(true);

    stream.state = streamState({ working: active });
    rerender(app());
    // The pause before a question: an agent turn lands while the agent still works.
    stream.state = streamState({ working: active, items: [agentSaid('m2', 'One moment')] });
    rerender(app());

    expect(screen.getByText('One moment')).toBeInTheDocument();
    expect(screen.getByLabelText(BUBBLE)).toBeInTheDocument();
  });

  it('shows the same way whatever the agent sends next', () => {
    stream.state = streamState({
      working: working(true),
      items: [agentSentMedia('md1', ['See all']), pendingQuestion()],
    });
    render(app());

    expect(screen.getByLabelText(BUBBLE)).toBeInTheDocument();
  });

  describe('frame lifetime', () => {
    beforeEach(() => {
      vi.useFakeTimers();
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    it('hides once the frame lifetime passes with no later frame', () => {
      stream.state = streamState({ working: working(true, '1-0', 10) });
      render(app());
      expect(screen.getByLabelText(BUBBLE)).toBeInTheDocument();

      act(() => {
        vi.advanceTimersByTime(9_999);
      });
      expect(screen.getByLabelText(BUBBLE)).toBeInTheDocument();

      act(() => {
        vi.advanceTimersByTime(1);
      });
      expect(screen.queryByLabelText(BUBBLE)).not.toBeInTheDocument();
    });

    it('restarts the lifetime on every repeated assert', () => {
      stream.state = streamState({ working: working(true, '1-0', 10) });
      const { rerender } = render(app());

      act(() => {
        vi.advanceTimersByTime(8_000);
      });
      stream.state = streamState({ working: working(true, '2-0', 10) });
      rerender(app());
      act(() => {
        vi.advanceTimersByTime(8_000);
      });

      expect(screen.getByLabelText(BUBBLE)).toBeInTheDocument();
    });
  });

  it('hides when the stream drops and comes back with the replayed frame on reconnect', () => {
    const active = working(true);
    stream.state = streamState({ working: active });
    const { rerender } = render(app());

    stream.state = streamState({ working: active, connected: false, error: new Error('dropped') });
    rerender(app());
    expect(screen.queryByLabelText(BUBBLE)).not.toBeInTheDocument();
    expect(screen.getByText('Reconnecting…')).toBeInTheDocument();

    // The reconnected stream replays the retained frame as a new frame.
    stream.state = streamState({ working: working(true) });
    rerender(app());
    expect(screen.getByLabelText(BUBBLE)).toBeInTheDocument();
  });

  it('stays hidden after a reconnect that replays no frame', () => {
    const active = working(true);
    stream.state = streamState({ working: active });
    const { rerender } = render(app());

    stream.state = streamState({ working: active, connected: false });
    rerender(app());
    stream.state = streamState({ working: active });
    rerender(app());

    expect(screen.queryByLabelText(BUBBLE)).not.toBeInTheDocument();
  });

  it('hides when the session has ended', () => {
    stream.state = streamState({ working: working(true) });
    const { rerender } = render(app());

    stream.state = streamState({ working: working(true), sessionExpired: true });
    rerender(app());

    expect(screen.queryByLabelText(BUBBLE)).not.toBeInTheDocument();
  });

  it('never carries into a new conversation', async () => {
    const user = userEvent.setup();
    stream.state = streamState({ working: working(true) });
    render(app());
    expect(screen.getByLabelText(BUBBLE)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'New conversation' }));
    await user.click(screen.getByRole('button', { name: 'Start new' }));

    expect(await screen.findByText('Start the conversation')).toBeInTheDocument();
    expect(screen.queryByLabelText(BUBBLE)).not.toBeInTheDocument();
  });
});

describe('new conversation', () => {
  it('confirms first, then rotates the session and clears the screen', async () => {
    const user = userEvent.setup();
    render(app());

    await send(user, 'hello');
    expect(await screen.findByLabelText('Sent')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'New conversation' }));
    expect(api.rotateSession).not.toHaveBeenCalled();

    await user.click(screen.getByRole('button', { name: 'Start new' }));

    await waitFor(() => {
      expect(api.rotateSession).toHaveBeenCalledTimes(1);
    });
    // The fresh session is minted for THIS page's web route — a session serves one.
    // No `?tai_entry=` on this page URL, so the rotate carries no entry code.
    expect(api.rotateSession).toHaveBeenCalledWith('site-alpha', null);
    expect(await screen.findByText('Start the conversation')).toBeInTheDocument();
    expect(screen.queryByText('hello')).not.toBeInTheDocument();
  });

  it('keeps the focus on "Start new" while the session rotates and after a refusal', async () => {
    const user = userEvent.setup();
    let refuse = (_error: Error): void => undefined;
    api.rotateSession.mockReturnValue(
      new Promise<void>((_resolve, reject) => {
        refuse = reject;
      }),
    );
    render(app());
    await user.click(screen.getByRole('button', { name: 'New conversation' }));
    const start = screen.getByRole('button', { name: 'Start new' });

    await user.click(start);
    expect(start).toHaveFocus();
    expect(start).not.toBeDisabled();
    expect(start).toHaveAttribute('aria-disabled', 'true');
    expect(start).toHaveTextContent('Starting…');
    await user.keyboard('{Enter}');
    expect(api.rotateSession).toHaveBeenCalledTimes(1);

    await act(async () => {
      refuse(new ChatApiError('Try again.', 500, null));
    });
    expect(screen.getByRole('alert')).toHaveTextContent('Try again.');
    expect(start).toHaveFocus();
    expect(start).not.toHaveAttribute('aria-disabled');
  });

  it('re-presents the URL entry code on a rotation and never strips it', async () => {
    window.history.replaceState({}, '', '/api/channels/web/chat/site-alpha?tai_entry=code-xyz');
    try {
      const user = userEvent.setup();
      render(app());

      await user.click(screen.getByRole('button', { name: 'New conversation' }));
      await user.click(screen.getByRole('button', { name: 'Start new' }));

      await waitFor(() => {
        expect(api.rotateSession).toHaveBeenCalledTimes(1);
      });
      // A gated route admits the fresh session only with the code from the URL.
      expect(api.rotateSession).toHaveBeenCalledWith('site-alpha', 'code-xyz');
      // Unlike `pair`, the entry code is NOT stripped — a reload must re-present it.
      expect(new URLSearchParams(window.location.search).get('tai_entry')).toBe('code-xyz');
    } finally {
      window.history.replaceState({}, '', '/');
    }
  });

  it('keeps a send from the old conversation out of the fresh one', async () => {
    const user = userEvent.setup();
    let accept = (_sent: SentMessage): void => undefined;
    api.sendMessage.mockReturnValue(
      new Promise<SentMessage>((resolve) => {
        accept = resolve;
      }),
    );
    render(app());

    await send(user, 'hello');
    await user.click(screen.getByRole('button', { name: 'New conversation' }));
    await user.click(screen.getByRole('button', { name: 'Start new' }));
    expect(await screen.findByText('Start the conversation')).toBeInTheDocument();

    // The old send lands after the rotate and must not touch the fresh conversation.
    await act(async () => {
      accept(accepted('msg-1'));
    });

    expect(screen.getByText('Start the conversation')).toBeInTheDocument();
  });

  it('keeps a refusal from the old conversation from killing the fresh one', async () => {
    const user = userEvent.setup();
    let refuse = (_err: unknown): void => undefined;
    api.sendMessage.mockReturnValue(
      new Promise<string>((_resolve, reject) => {
        refuse = reject;
      }),
    );
    render(app());

    await send(user, 'hello');
    await user.click(screen.getByRole('button', { name: 'New conversation' }));
    await user.click(screen.getByRole('button', { name: 'Start new' }));
    expect(await screen.findByText('Start the conversation')).toBeInTheDocument();

    // The session that refused it is the one the visitor just left — the session
    // they are on now was minted by the rotate and is alive.
    await act(async () => {
      refuse(new ChatApiError('Your chat session ended.', 401, 'session_missing'));
    });

    expect(screen.queryByText(/Your chat session ended/)).not.toBeInTheDocument();
    expect(screen.getByLabelText('Message')).toBeEnabled();
    expect(screen.getByRole('button', { name: 'New conversation' })).toBeEnabled();
  });

  it('keeps an answer from the old conversation from killing the fresh one', async () => {
    const user = userEvent.setup();
    let refuse = (_err: unknown): void => undefined;
    api.answerQuestion.mockReturnValue(
      new Promise<void>((_resolve, reject) => {
        refuse = reject;
      }),
    );
    stream.state = streamState({ items: [pendingQuestion()] });
    const { rerender } = render(app());

    await user.click(screen.getByRole('button', { name: 'Yes' }));

    // The rotate drops the session the answer was sent on, and the fresh stream
    // carries none of the old conversation's items.
    await user.click(screen.getByRole('button', { name: 'New conversation' }));
    await user.click(screen.getByRole('button', { name: 'Start new' }));
    stream.state = streamState();
    rerender(app());
    expect(await screen.findByText('Start the conversation')).toBeInTheDocument();

    // The session that refused the answer is the one the visitor just left — the
    // session they are on now was minted by the rotate and is alive.
    await act(async () => {
      refuse(new ChatApiError('Your chat session ended.', 401, 'session_missing'));
    });

    expect(screen.queryByText(/Your chat session ended/)).not.toBeInTheDocument();
    expect(screen.getByLabelText('Message')).toBeEnabled();
    expect(screen.getByRole('button', { name: 'New conversation' })).toBeEnabled();
  });

  it('opens the fresh conversation at the tail, however the old one was left', async () => {
    const user = userEvent.setup();
    stream.state = streamState({ items: [agentSaid('m1', 'one'), agentSaid('m2', 'two')] });
    // jsdom measures nothing, so the heights are declared outright, before the page opens
    // at its tail: the visitor then scrolls up, which detaches the follow and reveals the
    // jump.
    vi.spyOn(Element.prototype, 'scrollHeight', 'get').mockReturnValue(1000);
    vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(100);
    const { rerender } = render(app());
    const region = screen.getByTestId('transcript');
    region.scrollTop = 0;
    fireEvent.scroll(region);
    expect(screen.getByTestId('jump-to-latest')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'New conversation' }));
    await user.click(screen.getByRole('button', { name: 'Start new' }));
    stream.state = streamState();
    rerender(app());
    expect(await screen.findByText('Start the conversation')).toBeInTheDocument();

    // Where the visitor was reading belongs to the conversation they left. An
    // empty fresh one has nothing below the fold and nothing missed, so offering
    // to jump to a latest that is the only thing on screen is a leftover.
    expect(screen.queryByTestId('jump-to-latest')).not.toBeInTheDocument();
  });

  it('leaves the conversation alone when the rotate is refused', async () => {
    const user = userEvent.setup();
    api.rotateSession.mockRejectedValueOnce(new ChatApiError('This page went stale.', 403, null));
    render(app());

    await user.click(screen.getByRole('button', { name: 'New conversation' }));
    await user.click(screen.getByRole('button', { name: 'Start new' }));

    expect(await screen.findByText('This page went stale.')).toBeInTheDocument();
  });
});

describe('the confirm dialog', () => {
  it('rotates nothing when the visitor backs out', async () => {
    const user = userEvent.setup();
    render(app());

    await user.click(screen.getByRole('button', { name: 'New conversation' }));
    await user.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(api.rotateSession).not.toHaveBeenCalled();
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });
  });
});
