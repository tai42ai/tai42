/**
 * The words panel on a web route's drill-in: it loads the route's words into one input
 * per member, saves the set inputs (an empty input is left unset) through the replace
 * door, clears them through the clear door after a confirm, shows a refused save's field
 * error on that field, surfaces every other failure loudly, and offers each write only to a
 * caller who may make it. Where the web channel's routes are not mounted it shows its
 * unavailable card and makes no request.
 */
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';

import { renderWordsPanel, scopedProjection, withFailedRoll } from './test-utils';

function apiError(message: string, status: number): Error {
  return Object.assign(new Error(message), { name: 'ApiError', status });
}

const SET_WORDS = {
  page: { entry_refused: { heading: 'Private chat' } },
  transport: { busy: 'Please wait a moment.' },
};

const NO_WORDS = () => Promise.reject(apiError('no words are set for this web route', 404));

describe('WordsPanel — loading', () => {
  it("loads the route's words under the captured base into their inputs", async () => {
    const getWords = vi.fn().mockResolvedValue(SET_WORDS);
    const { request } = renderWordsPanel({ getWords }, { base: '/api/chat-alt' });

    expect(await screen.findByLabelText('Busy')).toHaveValue('Please wait a moment.');
    expect(screen.getByLabelText('Entry refused: heading')).toHaveValue('Private chat');
    expect(screen.getByLabelText('Entry refused: text')).toHaveValue('');
    expect(screen.getByLabelText('Entry refused')).toHaveValue('');
    expect(request.mock.calls[0]?.[0]).toBe('/api/chat-alt/words/web-ident');
    expect(getWords).toHaveBeenCalledWith('web-ident', expect.anything());
  });

  it('offers one input per page heading, page text and sentence', async () => {
    renderWordsPanel({ getWords: vi.fn().mockImplementation(NO_WORDS) });
    await screen.findByLabelText('Busy');
    expect(screen.getAllByRole('textbox')).toHaveLength(4 * 2 + 20);
  });

  it('says no words are set when the door answers 404, and offers no clear', async () => {
    renderWordsPanel({ getWords: vi.fn().mockImplementation(NO_WORDS) });
    expect(
      await screen.findByText(
        'No words are set for this route, so every page and sentence draws the built-in English.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByLabelText('Busy')).toHaveValue('');
    expect(screen.queryByRole('button', { name: 'Clear words' })).not.toBeInTheDocument();
  });

  it('shows a skeleton while the words load', async () => {
    renderWordsPanel({ getWords: vi.fn().mockReturnValue(new Promise(() => undefined)) });
    await screen.findByRole('heading', { name: 'Words' });
    expect(document.querySelector('.tai-skeleton')).not.toBeNull();
  });

  it('raises a read failure loudly and retries', async () => {
    const user = userEvent.setup();
    const getWords = vi
      .fn()
      .mockRejectedValueOnce(apiError('words read boom', 500))
      .mockResolvedValue(SET_WORDS);
    renderWordsPanel({ getWords });

    expect(await screen.findByRole('alert')).toHaveTextContent('words read boom');
    await user.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByLabelText('Busy')).toHaveValue('Please wait a moment.');
  });

  it('shows a 401 on the words read at once, with no retry', async () => {
    const unauthorized = Object.assign(new Error('unauthorized'), {
      name: 'ApiUnauthorizedError',
      status: 401,
    });
    const getWords = vi.fn().mockRejectedValue(unauthorized);
    renderWordsPanel({ getWords });
    expect(await screen.findByRole('alert')).toHaveTextContent('unauthorized');
    expect(getWords).toHaveBeenCalledTimes(1);
  });

  it('shows the unavailable card and makes no request where the channel is not mounted', async () => {
    const getWords = vi.fn();
    const { request } = renderWordsPanel({ getWords }, { base: null });
    expect(await screen.findByRole('heading', { name: 'Words' })).toBeInTheDocument();
    expect(screen.getByText('Words unavailable')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save words' })).not.toBeInTheDocument();
    expect(request).not.toHaveBeenCalled();
  });
});

describe('WordsPanel — saving', () => {
  it('saves the set inputs and leaves an emptied input unset', async () => {
    const user = userEvent.setup();
    const saved = {
      page: { entry_refused: { heading: 'Private chat' } },
      transport: { not_sent: '{subject} was refused.' },
    };
    const replaceWords = vi.fn().mockResolvedValue(saved);
    renderWordsPanel({ getWords: vi.fn().mockResolvedValue(SET_WORDS), replaceWords });

    await user.clear(await screen.findByLabelText('Busy'));
    await user.type(screen.getByLabelText('Not sent'), '{{subject} was refused.');
    await user.click(screen.getByRole('button', { name: 'Save words' }));

    await waitFor(() => {
      expect(replaceWords).toHaveBeenCalledWith('web-ident', saved);
    });
    expect(await screen.findByText('Words saved.', { selector: '[role="status"]' })).toBeVisible();
    expect(screen.getByLabelText('Busy')).toHaveValue('');
    expect(screen.getByLabelText('Not sent')).toHaveValue('{subject} was refused.');
  });

  it('says "Words saved." in a region that stands before it', async () => {
    const user = userEvent.setup();
    const replaceWords = vi.fn().mockResolvedValue(SET_WORDS);
    renderWordsPanel({ getWords: vi.fn().mockResolvedValue(SET_WORDS), replaceWords });

    const save = await screen.findByRole('button', { name: 'Save words' });
    const standing = screen.getAllByRole('status');
    for (const region of standing) expect(region).toBeEmptyDOMElement();

    await user.click(save);
    const said = await screen.findByText('Words saved.');
    expect(standing).toContain(said);
  });

  it('offers no save while no input is set, since the door refuses empty words', async () => {
    const user = userEvent.setup();
    const replaceWords = vi.fn();
    renderWordsPanel({ getWords: vi.fn().mockResolvedValue(SET_WORDS), replaceWords });

    await user.clear(await screen.findByLabelText('Busy'));
    const save = screen.getByRole('button', { name: 'Save words' });
    expect(save).toBeEnabled();
    await user.clear(screen.getByLabelText('Entry refused: heading'));
    expect(save).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Clear words' })).toBeEnabled();

    await user.type(screen.getByLabelText('Failed'), 'That did not go through.');
    expect(save).toBeEnabled();
    expect(replaceWords).not.toHaveBeenCalled();
  });

  it('keeps the focus on "Save words" while the save runs and after a refusal', async () => {
    const user = userEvent.setup();
    let refuse = (_error: Error): void => {};
    const replaceWords = vi.fn(
      () =>
        new Promise((_resolve, reject) => {
          refuse = reject;
        }),
    );
    renderWordsPanel({ getWords: vi.fn().mockResolvedValue(SET_WORDS), replaceWords });

    const save = await screen.findByRole('button', { name: 'Save words' });
    await user.click(save);
    await waitFor(() => expect(save).toHaveTextContent('Saving…'));
    expect(save).toHaveFocus();
    expect(save).not.toBeDisabled();
    expect(save).toHaveAttribute('aria-disabled', 'true');
    await user.keyboard('{Enter}');
    expect(replaceWords).toHaveBeenCalledTimes(1);

    refuse(apiError('words write boom', 500));
    expect(await screen.findByRole('alert')).toHaveTextContent('words write boom');
    expect(save).toHaveFocus();
    expect(save).toHaveTextContent('Save words');
    expect(save).not.toHaveAttribute('aria-disabled');
  });

  it("shows a refused save's field error on that field", async () => {
    const user = userEvent.setup();
    const replaceWords = vi
      .fn()
      .mockRejectedValue(
        apiError('invalid request body: page.entry_refused.text: String should match pattern', 422),
      );
    renderWordsPanel({ getWords: vi.fn().mockImplementation(NO_WORDS), replaceWords });

    await user.type(await screen.findByLabelText('Entry refused: text'), '   ');
    await user.click(screen.getByRole('button', { name: 'Save words' }));

    const input = screen.getByLabelText('Entry refused: text');
    await waitFor(() => {
      expect(input).toHaveAttribute('aria-invalid', 'true');
    });
    // The field's own error is the one alert: the refusal is not repeated as a panel error.
    const alerts = screen.getAllByRole('alert');
    expect(alerts).toHaveLength(1);
    expect(alerts[0]).toHaveTextContent('String should match pattern');
    expect(input).toHaveAccessibleDescription(/String should match pattern/);
  });

  it("shows each of a refused save's field errors on its own field", async () => {
    const user = userEvent.setup();
    const replaceWords = vi
      .fn()
      .mockRejectedValue(
        apiError(
          'invalid request body: transport.busy: String should match pattern; transport.failed: Value error, a; b',
          422,
        ),
      );
    renderWordsPanel({ getWords: vi.fn().mockResolvedValue(SET_WORDS), replaceWords });

    await user.click(await screen.findByRole('button', { name: 'Save words' }));

    const busy = screen.getByLabelText('Busy');
    const failed = screen.getByLabelText('Failed');
    await waitFor(() => {
      expect(busy).toHaveAttribute('aria-invalid', 'true');
    });
    expect(failed).toHaveAttribute('aria-invalid', 'true');
    expect(busy).toHaveAccessibleDescription(/String should match pattern/);
    expect(failed).toHaveAccessibleDescription(/Value error, a; b/);
    expect(screen.getAllByRole('alert')).toHaveLength(2);
  });

  it('drops a field error once that field is edited', async () => {
    const user = userEvent.setup();
    const replaceWords = vi
      .fn()
      .mockRejectedValue(apiError('invalid request body: transport.busy: too long', 422));
    renderWordsPanel({ getWords: vi.fn().mockResolvedValue(SET_WORDS), replaceWords });

    await user.click(await screen.findByRole('button', { name: 'Save words' }));
    expect(await screen.findByText('too long')).toBeInTheDocument();
    await user.type(screen.getByLabelText('Busy'), '!');
    expect(screen.queryByText('too long')).not.toBeInTheDocument();
  });

  it.each([
    ['a refusal naming no field', apiError('invalid request body: Input should be an object', 422)],
    [
      'a refusal at a path no input edits beside a field refusal',
      apiError(
        'invalid request body: transport.busy: too long; page: Extra inputs are not permitted',
        422,
      ),
    ],
    ['any other failure', apiError('words store boom', 500)],
  ])('raises a failed save loudly (%s)', async (_label, error) => {
    const user = userEvent.setup();
    renderWordsPanel({
      getWords: vi.fn().mockResolvedValue(SET_WORDS),
      replaceWords: vi.fn().mockRejectedValue(error),
    });

    await user.click(await screen.findByRole('button', { name: 'Save words' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(error.message);
  });
});

describe('WordsPanel — clearing', () => {
  it('clears the words after a confirm and empties every input', async () => {
    const user = userEvent.setup();
    const clearWords = vi.fn().mockResolvedValue({ status: 'cleared' });
    renderWordsPanel({ getWords: vi.fn().mockResolvedValue(SET_WORDS), clearWords });

    await user.click(await screen.findByRole('button', { name: 'Clear words' }));
    const dialog = await screen.findByRole('dialog');
    expect(clearWords).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole('button', { name: 'Clear words' }));

    await waitFor(() => {
      expect(clearWords).toHaveBeenCalledWith('web-ident');
    });
    expect(
      await screen.findByText(
        'No words are set for this route, so every page and sentence draws the built-in English.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByLabelText('Busy')).toHaveValue('');
    expect(screen.getByLabelText('Entry refused: heading')).toHaveValue('');
  });

  it('shows a failed clear in the dialog and keeps the words', async () => {
    const user = userEvent.setup();
    const clearWords = vi.fn().mockRejectedValue(apiError('clear boom', 500));
    renderWordsPanel({ getWords: vi.fn().mockResolvedValue(SET_WORDS), clearWords });

    await user.click(await screen.findByRole('button', { name: 'Clear words' }));
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'Clear words' }));

    expect(await within(dialog).findByRole('alert')).toHaveTextContent('clear boom');
    expect(screen.getByLabelText('Busy')).toHaveValue('Please wait a moment.');
  });

  it('names the write in a failed clear whose reply carries a roll', async () => {
    const user = userEvent.setup();
    const clearWords = vi.fn().mockRejectedValue(withFailedRoll(apiError('clear boom', 500)));
    renderWordsPanel({ getWords: vi.fn().mockResolvedValue(SET_WORDS), clearWords });

    await user.click(await screen.findByRole('button', { name: 'Clear words' }));
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'Clear words' }));

    expect(await within(dialog).findByText('clear boom')).toBeInTheDocument();
    expect(within(dialog).getByText('clear words')).toBeInTheDocument();
  });
});

describe('WordsPanel — what the caller may write', () => {
  it.each([
    ['neither write to a reader', ['GET'], { save: false, clear: false }],
    ['the save alone to a caller who may only save', ['GET', 'PUT'], { save: true, clear: false }],
    [
      'the clear alone to a caller who may only clear',
      ['GET', 'DELETE'],
      { save: false, clear: true },
    ],
  ])('offers %s', async (_label, methods, offered) => {
    renderWordsPanel(
      { getWords: vi.fn().mockResolvedValue(SET_WORDS) },
      {
        base: '/api/chat-alt',
        projection: scopedProjection({ '/api/chat-alt/words/{identity}': methods }),
      },
    );
    expect(await screen.findByLabelText('Busy')).toHaveValue('Please wait a moment.');
    expect(screen.queryByRole('button', { name: 'Save words' }) !== null).toBe(offered.save);
    expect(screen.queryByRole('button', { name: 'Clear words' }) !== null).toBe(offered.clear);
  });
});
