import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { EndedBanner } from '@/chat-banner';
import { BrokenBody } from '@/chat-broken-body';

/** The page's mount, with the route's own refusal words when it set any. */
function mountRoot(words: Record<string, string> | null): void {
  const root = document.createElement('div');
  root.id = 'root';
  if (words !== null) root.dataset.words = JSON.stringify(words);
  document.body.appendChild(root);
}

afterEach(() => {
  cleanup();
  document.body.innerHTML = '';
});

describe('EndedBanner', () => {
  it("says the route's own ended sentence beside its Reload button", () => {
    mountRoot({ session_ended: 'This talk is over.' });
    render(<EndedBanner />);

    expect(screen.getByRole('alert')).toHaveTextContent('This talk is over.');
    expect(screen.getByRole('button', { name: 'Reload' })).toBeInTheDocument();
  });

  it('says the built-in sentence when the route set none', () => {
    mountRoot(null);
    render(<EndedBanner />);

    expect(screen.getByRole('alert')).toHaveTextContent(
      'Your chat session ended — reload the page to start a new one.',
    );
  });
});

describe('BrokenBody', () => {
  it("says the route's own sentence for a store that is off, with no retry", () => {
    mountRoot({ not_switched_on: 'We open on Monday.' });
    render(<BrokenBody disabled onRetry={vi.fn()} />);

    expect(screen.getByRole('alert')).toHaveTextContent('We open on Monday.');
    expect(screen.queryByRole('button')).not.toBeInTheDocument();
  });

  it('says the built-in sentence when the route set none', () => {
    mountRoot(null);
    render(<BrokenBody disabled onRetry={vi.fn()} />);

    expect(screen.getByRole('alert')).toHaveTextContent(
      'Chat is not switched on for this deployment.',
    );
  });
});
