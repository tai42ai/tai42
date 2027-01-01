import { act, cleanup, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ChatApiError } from '@/api';
import { question, renderCard } from '@/question-card.test-support';

afterEach(() => {
  cleanup();
});

/** An answer door a case refuses by hand. */
function refusableAnswer() {
  let reject = (_error: Error): void => undefined;
  const onAnswer = vi.fn(
    () =>
      new Promise<void>((_resolve, refuse) => {
        reject = refuse;
      }),
  );
  return {
    onAnswer,
    refuse: () =>
      act(async () => {
        reject(new ChatApiError('That answer was not accepted.', 400, null));
      }),
  };
}

/** The control holds the focus and refuses a press; a browser drops the focus of a natively
 * disabled control, which jsdom does not, so that attribute is checked on its own. */
function expectHeld(control: HTMLElement): void {
  expect(control).toHaveFocus();
  expect(control).not.toBeDisabled();
  expect(control).toHaveAttribute('aria-disabled', 'true');
}

function expectFree(control: HTMLElement): void {
  expect(control).toHaveFocus();
  expect(control).toBeEnabled();
  expect(control).not.toHaveAttribute('aria-disabled');
}

describe('a question keeps the focus while its answer is sending', () => {
  it('keeps it in the reply field after Enter, read-only until the answer is refused', async () => {
    const user = userEvent.setup();
    const { onAnswer, refuse } = refusableAnswer();
    renderCard(question('text'), { onAnswer });
    const field = screen.getByRole('textbox');

    await user.type(field, 'ship it{Enter}');
    expect(field).toHaveFocus();
    expect(field).not.toBeDisabled();
    expect(field).toHaveAttribute('readonly');
    await user.keyboard('!{Enter}');
    expect(field).toHaveValue('ship it');
    expect(onAnswer).toHaveBeenCalledTimes(1);

    await refuse();
    expect(field).toHaveFocus();
    expect(field).not.toHaveAttribute('readonly');
    expect(field).toHaveValue('ship it');
  });

  it('keeps it on the pressed Answer button, which reads the sending word', async () => {
    const user = userEvent.setup();
    const { onAnswer, refuse } = refusableAnswer();
    renderCard(question('text'), { onAnswer });

    await user.type(screen.getByRole('textbox'), 'ship it');
    const answer = screen.getByRole('button', { name: 'Answer' });
    await user.click(answer);
    expectHeld(answer);
    expect(answer).toHaveTextContent('Sending your answer…');
    await user.keyboard('{Enter}');
    expect(onAnswer).toHaveBeenCalledTimes(1);

    await refuse();
    expectFree(answer);
    expect(answer).toHaveTextContent('Answer');
  });

  it.each([
    ['confirm', 'Yes', 'No'],
    ['confirm', 'No', 'Yes'],
    ['select', 'Tonight', 'Now'],
  ] as const)('keeps it on the pressed button of a %s: %s', async (format, pressed, other) => {
    const user = userEvent.setup();
    const { onAnswer, refuse } = refusableAnswer();
    renderCard(question(format), { onAnswer });
    const button = screen.getByRole('button', { name: pressed });

    await user.click(button);
    expectHeld(button);
    expect(screen.getByRole('status', { name: 'Sending your answer' })).toBeInTheDocument();
    await user.keyboard('{Enter}');
    await user.click(screen.getByRole('button', { name: other }));
    expect(onAnswer).toHaveBeenCalledTimes(1);

    button.focus();
    await refuse();
    expectFree(button);
  });
});
