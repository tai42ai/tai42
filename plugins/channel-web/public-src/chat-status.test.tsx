import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { ConnectionStatus } from '@/chat-status';
import { mountPageRoot } from '@/page-root.test-support';

afterEach(cleanup);

describe('ConnectionStatus', () => {
  it("says the route's own text for a part it could not show", () => {
    mountPageRoot({}, { partly_unavailable: 'Ein Teil fehlt.' }, 'de');
    render(<ConnectionStatus reconnecting={false} frameDropped />);

    expect(screen.getByText('Ein Teil fehlt.')).toBeInTheDocument();
  });

  it.each([
    ['Reconnecting…', { reconnecting: true, frameDropped: false }],
    ["Part of this conversation couldn't be shown.", { reconnecting: false, frameDropped: true }],
  ])('says "%s" in a region that stands before it', (words, shown) => {
    const { rerender } = render(<ConnectionStatus reconnecting={false} frameDropped={false} />);
    const standing = screen.getAllByRole('status');
    for (const region of standing) expect(region).toBeEmptyDOMElement();

    rerender(<ConnectionStatus {...shown} />);
    expect(standing.filter((region) => region.textContent === words)).toHaveLength(1);
    expect(standing.every((region) => region.isConnected)).toBe(true);
    for (const region of standing) {
      expect(within(region).queryByRole('status')).not.toBeInTheDocument();
    }

    rerender(<ConnectionStatus reconnecting={false} frameDropped={false} />);
    for (const region of standing) expect(region).toBeEmptyDOMElement();
  });
});
