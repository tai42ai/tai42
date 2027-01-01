import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { EndedBanner } from '@/chat-banner';
import { BrokenBody } from '@/chat-broken-body';
import { mountPageRoot } from '@/page-root.test-support';

afterEach(() => {
  cleanup();
  document.body.innerHTML = '';
});

describe('EndedBanner', () => {
  it("says the route's own ended sentence beside its Reload button", () => {
    mountPageRoot({}, { session_ended: 'This talk is over.' });
    render(<EndedBanner />);

    expect(screen.getByRole('alert')).toHaveTextContent('This talk is over.');
    expect(screen.getByRole('button', { name: 'Reload' })).toBeInTheDocument();
  });

  it('says the built-in sentence when the route set none', () => {
    mountPageRoot();
    render(<EndedBanner />);

    expect(screen.getByRole('alert')).toHaveTextContent(
      'Your chat session ended — reload the page to start a new one.',
    );
  });
});

describe('BrokenBody', () => {
  it.each([
    [{}, "We can't reach the conversation right now — it will reconnect on its own."],
    [{ unreachable: 'The line is down.' }, 'The line is down.'],
  ])('says the conversation is out of reach, with a retry, with the route %j', (own, said) => {
    mountPageRoot({}, own);
    render(<BrokenBody disabled={false} onRetry={vi.fn()} />);

    expect(screen.getByRole('alert')).toHaveTextContent(said);
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
  });

  it("says the route's own sentence for a store that is off, with no retry", () => {
    mountPageRoot({}, { not_switched_on: 'We open on Monday.' });
    render(<BrokenBody disabled onRetry={vi.fn()} />);

    expect(screen.getByRole('alert')).toHaveTextContent('We open on Monday.');
    expect(screen.queryByRole('button')).not.toBeInTheDocument();
  });

  it('says the built-in sentence when the route set none', () => {
    mountPageRoot();
    render(<BrokenBody disabled onRetry={vi.fn()} />);

    expect(screen.getByRole('alert')).toHaveTextContent(
      'Chat is not switched on for this deployment.',
    );
  });
});
