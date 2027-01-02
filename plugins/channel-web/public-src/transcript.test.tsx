import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ReactElement } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  buildRows,
  dayLabel,
  GROUP_GAP_MS,
  isAtBottom,
  startOfNextDay,
  Transcript,
  type TranscriptEntry,
  type TranscriptProps,
} from '@/transcript';
import type { MediaItem } from '@/transcript-model';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const DAY = 86_400_000;
const NOW = Date.parse('2026-08-07T12:00:00Z');

function said(
  key: string,
  at: number,
  direction: 'in' | 'out' = 'in',
  text = key,
): TranscriptEntry {
  return {
    kind: 'message',
    key,
    direction,
    text,
    ts: new Date(at).toISOString(),
    media: null,
    reactions: [],
    status: null,
    error: null,
    retryId: null,
  };
}

function unavailable(key: string, at: number): TranscriptEntry {
  return { kind: 'unavailable', key, ts: new Date(at).toISOString() };
}

/** The visitor's own message carrying attachments, on the `in` side. */
function saidWithMedia(key: string, media: readonly MediaItem[], text = ''): TranscriptEntry {
  return {
    kind: 'message',
    key,
    direction: 'in',
    text,
    ts: new Date(NOW).toISOString(),
    media,
    reactions: [],
    status: null,
    error: null,
    retryId: null,
  };
}

describe('isAtBottom', () => {
  it('is true at the edge and within the slack', () => {
    expect(isAtBottom({ scrollHeight: 1000, scrollTop: 900, clientHeight: 100 })).toBe(true);
    expect(isAtBottom({ scrollHeight: 1000, scrollTop: 880, clientHeight: 100 })).toBe(true);
  });

  it('is false once the reader has scrolled past the slack', () => {
    expect(isAtBottom({ scrollHeight: 1000, scrollTop: 500, clientHeight: 100 })).toBe(false);
  });

  it('honours a caller-supplied slack', () => {
    expect(isAtBottom({ scrollHeight: 1000, scrollTop: 800, clientHeight: 100 }, 200)).toBe(true);
  });
});

describe('dayLabel', () => {
  it('names today and yesterday', () => {
    expect(dayLabel(NOW, NOW)).toBe('Today');
    expect(dayLabel(NOW - DAY, NOW)).toBe('Yesterday');
  });

  it('writes the date out for anything older', () => {
    expect(dayLabel(NOW - 5 * DAY, NOW)).not.toMatch(/today|yesterday/i);
  });
});

describe('startOfNextDay', () => {
  it('lands on the next local midnight', () => {
    const lateNight = new Date(2026, 7, 7, 23, 59, 30).getTime();

    const midnight = startOfNextDay(lateNight);

    expect(midnight - lateNight).toBe(30_000);
    expect(new Date(midnight).getHours()).toBe(0);
  });
});

describe('buildRows', () => {
  it('opens each day with a divider', () => {
    const rows = buildRows([said('a', NOW - DAY), said('b', NOW)], NOW);

    expect(rows.filter((row) => row.kind === 'day').map((row) => row.label)).toEqual([
      'Yesterday',
      'Today',
    ]);
  });

  it('keeps one group — and one time stamp — for messages sent close together', () => {
    const rows = buildRows([said('a', NOW - 60_000), said('b', NOW)], NOW);
    const entries = rows.filter((row) => row.kind === 'entry');

    expect(entries.map((row) => row.groupStart)).toEqual([true, false]);
    expect(entries[1]?.time).toBeNull();
  });

  it('starts a new group after a long silence', () => {
    const rows = buildRows([said('a', NOW - GROUP_GAP_MS), said('b', NOW)], NOW);
    const entries = rows.filter((row) => row.kind === 'entry');

    expect(entries.map((row) => row.groupStart)).toEqual([true, true]);
  });

  it('starts a new group when the speaker changes', () => {
    const rows = buildRows([said('a', NOW, 'in'), said('b', NOW, 'out')], NOW);
    const entries = rows.filter((row) => row.kind === 'entry');

    expect(entries.map((row) => row.groupStart)).toEqual([true, true]);
  });

  it('emits the unavailable placeholder as its own stampless row, transparent to grouping', () => {
    const rows = buildRows(
      [said('a', NOW, 'in'), unavailable('u1', NOW), said('b', NOW, 'out')],
      NOW,
    );

    // Its own row, in position, mirroring a day divider — never folded into an
    // entry row and never carrying a stamp.
    expect(rows.map((row) => row.kind)).toEqual(['day', 'entry', 'unavailable', 'entry']);

    const entries = rows.filter((row) => row.kind === 'entry');
    // The assistant reply after it groups exactly as if the placeholder were not
    // there: the speaker changed, so it opens its own group with its own stamp.
    expect(entries.map((row) => row.groupStart)).toEqual([true, true]);
    expect(entries[1]?.time).not.toBeNull();
  });

  it('does not let the placeholder merge or break a same-speaker run', () => {
    const close = buildRows(
      [said('a', NOW - 60_000, 'in'), unavailable('u1', NOW), said('b', NOW, 'in')],
      NOW,
    ).filter((row) => row.kind === 'entry');
    // Same speaker, close together: one group across the placeholder, no second
    // stamp — the placeholder never forces a break.
    expect(close.map((row) => row.groupStart)).toEqual([true, false]);
    expect(close[1]?.time).toBeNull();

    const apart = buildRows(
      [said('a', NOW - GROUP_GAP_MS, 'in'), unavailable('u1', NOW), said('b', NOW, 'in')],
      NOW,
    ).filter((row) => row.kind === 'entry');
    // The gap that breaks the run is measured between the two real messages, not
    // reset by the placeholder — so the break happens only because the gap rule
    // would break it anyway.
    expect(apart.map((row) => row.groupStart)).toEqual([true, true]);
  });
});

const noop = (): void => undefined;
const answer = (): Promise<void> => Promise.resolve();

function transcript(
  entries: readonly TranscriptEntry[],
  overrides: Partial<TranscriptProps> = {},
): ReactElement {
  return (
    <Transcript
      identity="site-alpha"
      entries={entries}
      settled={new Map()}
      typing={false}
      loading={false}
      locked={false}
      onAnswer={answer}
      onAnswered={noop}
      onRetry={noop}
      onSend={noop}
      onSubmitForm={answer}
      onReact={answer}
      pinToken={0}
      {...overrides}
    />
  );
}

function renderTranscript(
  entries: readonly TranscriptEntry[],
  overrides: Partial<TranscriptProps> = {},
) {
  return render(transcript(entries, overrides));
}

/** jsdom measures nothing, so the region's geometry is declared outright — the
 * assertions are about which affordance appears, never a pixel. */
function setGeometry(el: HTMLElement, scrollHeight: number, clientHeight: number): void {
  Object.defineProperty(el, 'scrollHeight', { value: scrollHeight, configurable: true });
  Object.defineProperty(el, 'clientHeight', { value: clientHeight, configurable: true });
}

/** The heights every element is laid out with, set before a render so its mount reaches the
 * tail. */
function layOut(scrollHeight: number, clientHeight: number): void {
  vi.spyOn(Element.prototype, 'scrollHeight', 'get').mockReturnValue(scrollHeight);
  vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(clientHeight);
}

/** A ResizeObserver a case fires by hand: `resize` reports a size change of one element to
 * every live observer watching it. */
function stubResizeObserver(): { resize: (el: Element) => void } {
  const live = new Map<ResizeObserver, { targets: Set<Element>; fire: () => void }>();
  vi.stubGlobal(
    'ResizeObserver',
    class implements ResizeObserver {
      constructor(callback: ResizeObserverCallback) {
        live.set(this, {
          targets: new Set(),
          fire: () => {
            callback([], this);
          },
        });
      }
      observe(el: Element): void {
        live.get(this)?.targets.add(el);
      }
      unobserve(el: Element): void {
        live.get(this)?.targets.delete(el);
      }
      disconnect(): void {
        live.get(this)?.targets.clear();
      }
    },
  );
  return {
    resize: (el) => {
      act(() => {
        for (const { targets, fire } of live.values()) if (targets.has(el)) fire();
      });
    },
  };
}

/** A pending confirm question on the transcript, keyed by its entry id. */
function asked(key: string, interactionId: string): TranscriptEntry {
  return {
    kind: 'question',
    key,
    ts: new Date(NOW).toISOString(),
    reactions: [],
    question: {
      kind: 'question',
      id: key,
      interactionId,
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
      ts: new Date(NOW).toISOString(),
    },
  };
}

describe('Transcript', () => {
  it('settles the card of the question a settled end names, and only that card', () => {
    renderTranscript([asked('q1', 'int-1'), asked('q2', 'int-2')], {
      settled: new Map([['int-1', 'answered']]),
    });

    expect(screen.getByText('Answered')).toBeInTheDocument();
    // The other question is still live: its controls are drawn, once.
    expect(screen.getAllByRole('button', { name: 'Yes' })).toHaveLength(1);
  });

  it('shows the opener until there is something to read', () => {
    renderTranscript([]);

    expect(screen.getByText('Start the conversation')).toBeInTheDocument();
  });

  it('waits on the backlog rather than claiming the conversation is empty', () => {
    renderTranscript([], { loading: true });

    expect(screen.queryByText('Start the conversation')).not.toBeInTheDocument();
    expect(screen.getByLabelText('Loading the conversation')).toBeInTheDocument();
  });

  it('says nothing while the replayed backlog lands, then announces politely', async () => {
    const { rerender } = renderTranscript([], { loading: true });

    expect(screen.getByTestId('transcript')).toHaveAttribute('aria-live', 'off');

    // The backlog settles: a returning visitor's stored conversation arrives in
    // this commit and must not be read out.
    rerender(transcript([said('a', NOW), said('b', NOW)]));
    expect(screen.getByTestId('transcript')).toHaveAttribute('aria-live', 'off');

    await waitFor(() => {
      expect(screen.getByTestId('transcript')).toHaveAttribute('aria-live', 'polite');
    });
  });

  it('re-dates its day dividers on a page left open across midnight', async () => {
    vi.useFakeTimers();
    const lateNight = new Date(2026, 7, 7, 23, 59, 30).getTime();
    vi.setSystemTime(lateNight);
    renderTranscript([said('a', lateNight)]);

    expect(screen.getByText('Today')).toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });

    // Nothing arrived and nothing was scrolled: the divider has to stop calling
    // last night "Today" on its own.
    expect(screen.getByText('Yesterday')).toBeInTheDocument();
    expect(screen.queryByText('Today')).not.toBeInTheDocument();
  });

  it('shows the typing bubble on request', () => {
    renderTranscript([said('a', NOW)], { typing: true });

    expect(screen.getByLabelText('Typing a reply')).toBeInTheDocument();
  });

  it('offers jump-to-latest once the reader scrolls away, counting what they miss', async () => {
    const user = userEvent.setup();
    layOut(1000, 100);
    const { rerender } = renderTranscript([said('a', NOW), said('b', NOW)]);
    const region = screen.getByTestId('transcript');

    region.scrollTop = 0;
    fireEvent.scroll(region);

    expect(screen.getByTestId('jump-to-latest')).toHaveTextContent('Jump to latest');

    rerender(transcript([said('a', NOW), said('b', NOW), said('c', NOW), said('d', NOW)]));
    expect(screen.getByTestId('jump-to-latest')).toHaveTextContent('2 new');

    await user.click(screen.getByTestId('jump-to-latest'));
    expect(screen.queryByTestId('jump-to-latest')).not.toBeInTheDocument();
    expect(region.scrollTop).toBe(1000);
  });

  it.each(['the scroll box', 'the entry list'])(
    'keeps the newest message in view when %s changes height while at the tail',
    (changed) => {
      const { resize } = stubResizeObserver();
      renderTranscript([said('a', NOW), said('b', NOW)]);
      const region = screen.getByTestId('transcript');
      const list = screen.getByTestId('transcript-entries');
      expect(region).toContainElement(list);

      setGeometry(region, 1400, 100);
      region.scrollTop = 0;
      resize(changed === 'the scroll box' ? region : list);

      expect(region.scrollTop).toBe(1400);
      expect(screen.queryByTestId('jump-to-latest')).not.toBeInTheDocument();
    },
  );

  it('leaves a reader who scrolled away where they are when the content grows', () => {
    const { resize } = stubResizeObserver();
    layOut(1000, 100);
    renderTranscript([said('a', NOW), said('b', NOW)]);
    const region = screen.getByTestId('transcript');
    region.scrollTop = 200;
    fireEvent.scroll(region);

    setGeometry(region, 1400, 100);
    resize(screen.getByTestId('transcript-entries'));

    expect(region.scrollTop).toBe(200);
    expect(screen.getByTestId('jump-to-latest')).toBeInTheDocument();
  });

  it('keeps following when the content grows again before the event of its own scroll', () => {
    const { resize } = stubResizeObserver();
    renderTranscript([said('a', NOW), said('b', NOW)]);
    const region = screen.getByTestId('transcript');
    const list = screen.getByTestId('transcript-entries');

    setGeometry(region, 1400, 100);
    resize(list);
    // The browser delivers a scroll's event in the next frame, by when the content has
    // grown again, and once more before that frame's resize is observed.
    setGeometry(region, 1600, 100);
    fireEvent.scroll(region);
    expect(screen.queryByTestId('jump-to-latest')).not.toBeInTheDocument();
    setGeometry(region, 1800, 100);
    resize(list);

    expect(region.scrollTop).toBe(1800);
    expect(screen.queryByTestId('jump-to-latest')).not.toBeInTheDocument();
  });

  it('lets go of a reader who scrolls away in the frame the content grows in', () => {
    const { resize } = stubResizeObserver();
    layOut(1000, 100);
    renderTranscript([said('a', NOW), said('b', NOW)]);
    const region = screen.getByTestId('transcript');
    const list = screen.getByTestId('transcript-entries');

    // One frame: the reader's scroll event, then the resize, with no task between them.
    act(() => {
      region.scrollTop = 600;
      region.dispatchEvent(new Event('scroll'));
      setGeometry(region, 1400, 100);
      resize(list);
    });

    expect(region.scrollTop).toBe(600);
    expect(screen.getByTestId('jump-to-latest')).toBeInTheDocument();
  });

  it('leaves the browser to anchor the view only for a reader who scrolled away', () => {
    layOut(1000, 100);
    renderTranscript([said('a', NOW), said('b', NOW)]);
    const region = screen.getByTestId('transcript');
    expect(region).toHaveClass('tcw-transcript--following');

    region.scrollTop = 0;
    fireEvent.scroll(region);
    expect(region).not.toHaveClass('tcw-transcript--following');
  });

  it('follows the end again once the reader scrolls back to it', () => {
    const { resize } = stubResizeObserver();
    layOut(1000, 100);
    renderTranscript([said('a', NOW), said('b', NOW)]);
    const region = screen.getByTestId('transcript');
    const list = screen.getByTestId('transcript-entries');
    region.scrollTop = 200;
    fireEvent.scroll(region);
    region.scrollTop = 500;
    fireEvent.scroll(region);
    expect(screen.getByTestId('jump-to-latest')).toBeInTheDocument();

    region.scrollTop = 900;
    fireEvent.scroll(region);
    expect(screen.queryByTestId('jump-to-latest')).not.toBeInTheDocument();
    setGeometry(region, 1400, 100);
    resize(list);

    expect(region.scrollTop).toBe(1400);
  });

  it('returns a detached reader to the tail on their own send, unread-free', () => {
    layOut(1000, 100);
    const { rerender } = renderTranscript([said('a', NOW)]);
    const region = screen.getByTestId('transcript');

    region.scrollTop = 0;
    fireEvent.scroll(region);
    expect(screen.getByTestId('jump-to-latest')).toBeInTheDocument();

    rerender(transcript([said('a', NOW), said('mine', NOW)], { pinToken: 1 }));

    expect(screen.queryByTestId('jump-to-latest')).not.toBeInTheDocument();
    expect(region.scrollTop).toBe(1000);
  });

  it('retries the failed send it is asked about', async () => {
    const user = userEvent.setup();
    const onRetry = vi.fn();
    renderTranscript(
      [
        {
          kind: 'message',
          key: 'local-1',
          direction: 'in',
          text: 'hello',
          ts: new Date(NOW).toISOString(),
          media: null,
          reactions: [],
          status: 'failed',
          error: 'That did not send.',
          retryId: 'local-1',
        },
      ],
      { onRetry },
    );

    await user.click(screen.getByRole('button', { name: 'Retry' }));

    expect(onRetry).toHaveBeenCalledWith('local-1');
  });

  it('renders a media card entry in order and wires the send door to its chips', async () => {
    const user = userEvent.setup();
    const onSend = vi.fn();
    const media: TranscriptEntry = {
      kind: 'media',
      key: 'md1',
      ts: new Date(NOW).toISOString(),
      reactions: [],
      item: {
        kind: 'media',
        id: 'md1',
        text: 'Here you go',
        media: [
          { kind: 'image', url: 'https://example.com/a.png', caption: 'Item A', filename: null },
        ],
        options: [{ kind: 'reply', text: 'See all', description: null, id: null }],
        sections: null,
        header: null,
        footer: null,
        location: null,
        wording: null,
        ts: new Date(NOW).toISOString(),
      },
    };
    renderTranscript([media], { onSend });

    expect(screen.getByRole('img', { name: 'Item A' })).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'See all' }));
    expect(onSend).toHaveBeenCalledWith('See all', null);
  });

  it('renders a form card entry and wires the submission door to it', async () => {
    const user = userEvent.setup();
    const onSubmitForm = vi.fn().mockResolvedValue(undefined);
    const form: TranscriptEntry = {
      kind: 'form',
      key: 'f1',
      ts: new Date(NOW).toISOString(),
      reactions: [],
      item: {
        kind: 'form',
        id: 'f1',
        text: 'Fill this in',
        schema: { type: 'object', properties: { note: { type: 'string' } } },
        token: 'tok-1',
        media: null,
        location: null,
        formData: null,
        pages: null,
        wording: null,
        ts: new Date(NOW).toISOString(),
      },
    };
    renderTranscript([form], { onSubmitForm });

    expect(screen.getByText('Fill this in')).toBeInTheDocument();
    await user.type(screen.getByRole('textbox'), 'ship it');
    await user.click(screen.getByRole('button', { name: 'Send' }));

    expect(onSubmitForm).toHaveBeenCalledWith('tok-1', { note: 'ship it' });
  });

  it('renders an unavailable placeholder inside the log region, in order, not as a bubble', () => {
    const unavailable: TranscriptEntry = {
      kind: 'unavailable',
      key: 'u1',
      ts: new Date(NOW).toISOString(),
    };
    renderTranscript([said('a', NOW, 'out'), unavailable, said('b', NOW, 'in')]);

    const notice = screen.getByTestId('tcw-unavailable');
    expect(notice).toHaveTextContent('This message is unavailable.');
    expect(notice).toHaveAttribute('role', 'note');
    // Announced with the rest of the transcript: it sits inside the live log region.
    expect(screen.getByRole('log')).toContainElement(notice);
    expect(notice.querySelector('.tcw-bubble')).toBeNull();
  });

  it('renders a media card chip disabled once the session is locked', () => {
    const media: TranscriptEntry = {
      kind: 'media',
      key: 'md1',
      ts: new Date(NOW).toISOString(),
      reactions: [],
      item: {
        kind: 'media',
        id: 'md1',
        text: 'Here you go',
        media: null,
        options: [{ kind: 'reply', text: 'See all', description: null, id: null }],
        sections: null,
        header: null,
        footer: null,
        location: null,
        wording: null,
        ts: new Date(NOW).toISOString(),
      },
    };
    renderTranscript([media], { locked: true });

    expect(screen.getByRole('button', { name: 'See all' })).toBeDisabled();
  });

  it("renders a visitor's own inbound image above their bubble on the in side", () => {
    renderTranscript([
      saidWithMedia(
        'a',
        [
          {
            kind: 'image',
            url: 'https://app.example/api/interactions/media/abc',
            caption: 'a photo',
            filename: null,
          },
        ],
        'here you go',
      ),
    ]);

    const image = screen.getByRole('img', { name: 'a photo' });
    // The served ref reaches the src unchanged (same-origin under the page CSP).
    expect(image).toHaveAttribute('src', 'https://app.example/api/interactions/media/abc');
    const bubble = screen.getByText('here you go').closest('.tcw-bubble');
    expect(bubble).not.toBeNull();
    // The media element sits before the text bubble in the same group.
    expect(image.compareDocumentPosition(bubble as Node)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  });

  it("renders a visitor's own inbound document as a download chip with the served url", () => {
    renderTranscript([
      saidWithMedia('a', [
        {
          kind: 'document',
          url: 'https://app.example/api/interactions/media/doc',
          caption: null,
          filename: 'report.pdf',
        },
      ]),
    ]);

    const link = screen.getByRole('link');
    expect(link).toHaveAttribute('href', 'https://app.example/api/interactions/media/doc');
    expect(link).toHaveAttribute('download', 'report.pdf');
    expect(screen.getByText('report.pdf')).toBeInTheDocument();
  });

  it('renders a text-only inbound message as a bubble with no media element', () => {
    const { container } = renderTranscript([said('a', NOW, 'in', 'just text')]);

    expect(screen.getByText('just text')).toBeInTheDocument();
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('.tcw-media-in')).toBeNull();
  });

  it('renders an out-direction message carrying media on the out side above its bubble', () => {
    const { container } = renderTranscript([
      {
        kind: 'message',
        key: 'a',
        direction: 'out',
        text: 'here you go',
        ts: new Date(NOW).toISOString(),
        media: [
          {
            kind: 'image',
            url: 'https://app.example/api/interactions/media/abc',
            caption: 'a photo',
            filename: null,
          },
        ],
        reactions: [],
        status: null,
        error: null,
        retryId: null,
      },
    ]);

    // The media row keys its side off the message direction, so it never splits
    // across sides from its bubble.
    const mediaRow = container.querySelector('.tcw-media-out');
    expect(mediaRow).not.toBeNull();
    expect(container.querySelector('.tcw-media-in')).toBeNull();
    expect(mediaRow?.classList.contains('tcw-row--out')).toBe(true);

    const image = screen.getByRole('img', { name: 'a photo' });
    const bubble = screen.getByText('here you go').closest('.tcw-bubble');
    expect(bubble).not.toBeNull();
    expect(image.compareDocumentPosition(bubble as Node)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  });

  it('keeps the bubble for a failed optimistic blank-text media send, with its error and Retry', async () => {
    const user = userEvent.setup();
    const onRetry = vi.fn();
    renderTranscript(
      [
        {
          kind: 'message',
          key: 'local-1',
          direction: 'in',
          text: '',
          ts: new Date(NOW).toISOString(),
          media: [
            {
              kind: 'image',
              url: 'https://app.example/api/interactions/media/abc',
              caption: 'a photo',
              filename: null,
            },
          ],
          reactions: [],
          status: 'failed',
          error: 'That did not send.',
          retryId: 'local-1',
        },
      ],
      { onRetry },
    );

    // The media row and the bubble both render even though the text is blank —
    // the bubble carries the failure and its Retry.
    expect(screen.getByRole('img', { name: 'a photo' })).toBeInTheDocument();
    expect(screen.getByText('That did not send.')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Retry' }));
    expect(onRetry).toHaveBeenCalledWith('local-1');
  });

  it('keeps the sending indicator on a still-sending optimistic blank-text media send', () => {
    renderTranscript([
      {
        kind: 'message',
        key: 'local-1',
        direction: 'in',
        text: '',
        ts: new Date(NOW).toISOString(),
        media: [
          {
            kind: 'image',
            url: 'https://app.example/api/interactions/media/abc',
            caption: 'a photo',
            filename: null,
          },
        ],
        reactions: [],
        status: 'sending',
        error: null,
        retryId: null,
      },
    ]);

    expect(screen.getByRole('img', { name: 'a photo' })).toBeInTheDocument();
    expect(screen.getByLabelText('Sending')).toBeInTheDocument();
  });

  it('renders a caption-less media message as media alone, with no empty bubble', () => {
    const { container } = renderTranscript([
      saidWithMedia('a', [
        {
          kind: 'image',
          url: 'https://app.example/api/interactions/media/abc',
          caption: null,
          filename: null,
        },
      ]),
    ]);

    expect(container.querySelector('.tcw-media-in')).not.toBeNull();
    expect(container.querySelector('.tcw-bubble')).toBeNull();
  });
});
