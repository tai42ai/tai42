import { act, cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ChatApiError } from '@/api';
import {
  OwnReactions,
  type OwnReactionsProps,
  ReceivedReactions,
  type SendReaction,
} from '@/message-reactions';

afterEach(() => {
  cleanup();
});

function own(overrides: Partial<OwnReactionsProps> = {}) {
  return (
    <OwnReactions
      messageId="m1"
      emojis={[]}
      locked={false}
      onReact={() => Promise.resolve()}
      {...overrides}
    />
  );
}

/** A reaction door a case answers by hand. */
function heldDoor() {
  let accept = (): void => undefined;
  let reject = (_error: Error): void => undefined;
  const onReact = vi.fn<SendReaction>(
    () =>
      new Promise<void>((resolve, refuse) => {
        accept = resolve;
        reject = refuse;
      }),
  );
  return {
    onReact,
    accept: () =>
      act(async () => {
        accept();
      }),
    refuse: (message: string) =>
      act(async () => {
        reject(new ChatApiError(message, 503, null));
      }),
  };
}

const action = () => screen.getByRole('button', { name: 'React' });
const row = () => screen.queryByRole('group', { name: 'React to this message' });
const chipName = (emoji: string) => `Remove your reaction ${emoji}`;
const chip = (emoji: string) => screen.queryByRole('button', { name: chipName(emoji) });
const drawnChip = (emoji: string) => screen.getByRole('button', { name: chipName(emoji) });

describe('the React action', () => {
  it('opens one row of six emoji and closes it on a second tap', async () => {
    const user = userEvent.setup();
    render(own());
    expect(row()).not.toBeInTheDocument();
    expect(action()).toHaveAttribute('aria-expanded', 'false');

    await user.click(action());
    const choices = within(screen.getByRole('group', { name: 'React to this message' }));
    expect(choices.getAllByRole('button').map((one) => one.textContent)).toEqual([
      '👍',
      '❤️',
      '😂',
      '😮',
      '😢',
      '🙏',
    ]);
    expect(action()).toHaveAttribute('aria-expanded', 'true');

    await user.click(action());
    expect(row()).not.toBeInTheDocument();
  });

  it('sends the tapped emoji, closes the row and returns the focus, drawing no chip', async () => {
    const user = userEvent.setup();
    const { onReact, accept } = heldDoor();
    render(own({ onReact }));

    await user.click(action());
    await user.click(screen.getByRole('button', { name: '😂' }));

    expect(onReact).toHaveBeenCalledExactlyOnceWith('m1', '😂', false);
    expect(row()).not.toBeInTheDocument();
    expect(action()).toHaveFocus();
    await accept();
    expect(chip('😂')).not.toBeInTheDocument();
  });

  it('shows an emoji already put as pressed, and a tap on it takes it off', async () => {
    const user = userEvent.setup();
    const { onReact } = heldDoor();
    render(own({ emojis: ['👍'], onReact }));

    await user.click(action());
    expect(screen.getByRole('button', { name: '👍' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: '🙏' })).toHaveAttribute('aria-pressed', 'false');

    await user.click(screen.getByRole('button', { name: '👍' }));
    expect(onReact).toHaveBeenCalledExactlyOnceWith('m1', '👍', true);
  });

  it('is worked from the keyboard: Tab, Enter, Space and Escape', async () => {
    const user = userEvent.setup();
    const { onReact } = heldDoor();
    render(own({ emojis: ['🙏'], onReact }));

    await user.tab();
    expect(chip('🙏')).toHaveFocus();
    await user.tab();
    expect(action()).toHaveFocus();
    await user.keyboard('{Enter}');
    expect(row()).toBeInTheDocument();

    await user.keyboard('{Escape}');
    expect(row()).not.toBeInTheDocument();
    expect(action()).toHaveFocus();

    await user.keyboard(' ');
    await user.tab();
    await user.tab();
    expect(screen.getByRole('button', { name: '❤️' })).toHaveFocus();
    await user.keyboard('{Escape}');
    expect(row()).not.toBeInTheDocument();
    expect(action()).toHaveFocus();

    await user.keyboard('{Enter}');
    await user.tab();
    await user.keyboard(' ');
    expect(onReact).toHaveBeenCalledExactlyOnceWith('m1', '👍', false);
    expect(action()).toHaveFocus();
  });
});

describe('the state of a request', () => {
  it('holds the action and the chips while it runs, keeping the focus', async () => {
    const user = userEvent.setup();
    const { onReact, accept } = heldDoor();
    render(own({ emojis: ['👍', '🙏'], onReact }));

    await user.click(drawnChip('👍'));
    expect(onReact).toHaveBeenCalledExactlyOnceWith('m1', '👍', true);
    // Never before the frame: the chip stands until the stream takes it off.
    expect(chip('👍')).toHaveFocus();
    for (const control of [drawnChip('👍'), drawnChip('🙏'), action()]) {
      expect(control).toHaveAttribute('aria-disabled', 'true');
      // A browser drops the focus of a natively disabled control, which jsdom does not.
      expect(control).not.toBeDisabled();
      await user.click(control);
    }
    expect(onReact).toHaveBeenCalledTimes(1);
    expect(row()).not.toBeInTheDocument();

    await accept();
    for (const control of [chip('👍'), chip('🙏'), action()]) {
      expect(control).not.toHaveAttribute('aria-disabled');
    }
  });

  it('closes an open row when a chip is tapped', async () => {
    const user = userEvent.setup();
    render(own({ emojis: ['👍'] }));

    await user.click(action());
    await user.click(drawnChip('👍'));

    expect(row()).not.toBeInTheDocument();
  });

  it('shows a refusal under the entry until the next tap', async () => {
    const user = userEvent.setup();
    const { onReact, refuse } = heldDoor();
    render(own({ onReact }));

    await user.click(action());
    await user.click(screen.getByRole('button', { name: '👍' }));
    await refuse('Give me a minute.');

    expect(screen.getByRole('alert')).toHaveTextContent('Give me a minute.');
    expect(screen.getByRole('alert')).toHaveClass('tcw-send-error');
    expect(action()).not.toHaveAttribute('aria-disabled');

    await user.click(action());
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});

describe('the focus of a chip its frame takes away', () => {
  it('goes to React', async () => {
    const user = userEvent.setup();
    const { rerender } = render(own({ emojis: ['👍', '🙏'] }));
    await user.click(drawnChip('👍'));

    rerender(own({ emojis: ['🙏'] }));

    expect(chip('👍')).not.toBeInTheDocument();
    expect(action()).toHaveFocus();
  });

  it('stays where the visitor moved it', async () => {
    const user = userEvent.setup();
    const { rerender } = render(own({ emojis: ['👍', '🙏'] }));
    await user.click(drawnChip('👍'));
    await user.tab();
    expect(chip('🙏')).toHaveFocus();

    rerender(own({ emojis: ['🙏'] }));

    expect(chip('🙏')).toHaveFocus();
  });
});

describe('emoji that are no control', () => {
  it("shows the agent's side by side, each named, and nothing where there is none", () => {
    const { container, rerender } = render(<ReceivedReactions emojis={['👍', '🙏']} />);

    expect(screen.getByRole('img', { name: 'Reaction 👍' })).toHaveTextContent('👍');
    expect(screen.getByRole('img', { name: 'Reaction 🙏' })).toBeInTheDocument();
    expect(screen.queryByRole('button')).not.toBeInTheDocument();

    rerender(<ReceivedReactions emojis={[]} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("keeps the visitor's own once the session ended, with no action, an open row closed", async () => {
    const user = userEvent.setup();
    const { rerender } = render(own({ emojis: ['👍'] }));
    await user.click(action());

    rerender(own({ emojis: ['👍'], locked: true }));

    expect(screen.getByRole('img', { name: 'Reaction 👍' })).toBeInTheDocument();
    expect(screen.queryByRole('button')).not.toBeInTheDocument();
  });
});
