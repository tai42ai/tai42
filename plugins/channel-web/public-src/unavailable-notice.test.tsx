import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { mountPageRoot } from '@/page-root.test-support';
import { UnavailableNotice } from '@/unavailable-notice';

afterEach(cleanup);

describe('UnavailableNotice', () => {
  it.each([
    [{}, 'This message is unavailable.'],
    [{ message_unavailable: 'Nicht mehr da.' }, 'Nicht mehr da.'],
  ])("draws the page's text, with the route %j", (own, said) => {
    mountPageRoot({}, own, 'de');
    render(<UnavailableNotice />);

    expect(screen.getByText(said)).toBeInTheDocument();
  });

  it('is a static note, not a bubble, and carries the screenshot hook', () => {
    render(<UnavailableNotice />);
    const notice = screen.getByRole('note');

    expect(notice).toHaveClass('tcw-unavailable');
    expect(notice).toHaveAttribute('data-testid', 'tcw-unavailable');
    expect(notice.querySelector('.tcw-bubble')).toBeNull();
  });

  it('is not focusable and holds no interactive control', () => {
    render(<UnavailableNotice />);
    const notice = screen.getByRole('note');

    expect(notice).not.toHaveAttribute('tabindex');
    expect(notice.querySelector('button, a, input, [tabindex]')).toBeNull();
  });
});
