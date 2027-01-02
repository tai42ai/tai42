/**
 * The settings panel on a web route's drill-in: it loads the chat's own settings into one
 * input per setting, saves the set inputs (an empty input is left unset) through the replace
 * door, clears them through the clear door after a confirm, shows a refused save's field
 * error on that field, surfaces every other failure loudly, and offers each write only to a
 * caller who may make it. A list stored with no item is told from one left unset, and a number
 * box holding a text that is no number holds the save. Where the web channel's routes are not mounted it shows its
 * unavailable card and makes no request.
 */
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';

import { renderSettingsPanel, scopedProjection, withFailedRoll } from './test-utils';

function apiError(message: string, status: number): Error {
  return Object.assign(new Error(message), { name: 'ApiError', status });
}

const OWN_SETTINGS = {
  page_title: 'Acme chat',
  max_answer_retries: 2,
  media: { max_image_bytes: 1024, image_mime_allowlist: ['image/png', 'image/webp'] },
};

const NONE_SET = () => Promise.reject(apiError('no settings are set for this web route', 404));

/**
 * Types a text that is no number as a browser reads it: the box answers it as empty and says it
 * is bad input, until a value is written into the box.
 */
function typeNoNumber(box: HTMLElement): void {
  const validity = { badInput: true };
  Object.defineProperty(box, 'validity', { configurable: true, value: validity });
  const written = Object.getOwnPropertyDescriptor(box, 'value');
  if (written === undefined) throw new Error('React watches no value of the box');
  Object.defineProperty(box, 'value', {
    ...written,
    set(next: string) {
      validity.badInput = false;
      written.set?.call(box, next);
    },
  });
  fireEvent.input(box, { target: { value: '' } });
  validity.badInput = true;
  fireEvent.keyUp(box);
}

const NONE_NOTE =
  "No settings of its own are set for this chat, so the installation's values apply.";
const EMPTY_NOTE = "A field left empty uses the installation's value.";

describe('ChatSettingsPanel — loading', () => {
  it("loads the chat's settings under the captured base into their inputs", async () => {
    const getSettings = vi.fn().mockResolvedValue(OWN_SETTINGS);
    const { request } = renderSettingsPanel({ getSettings }, { base: '/api/chat-alt' });

    expect(await screen.findByLabelText('Page title')).toHaveValue('Acme chat');
    expect(screen.getByLabelText('Answer retries')).toHaveValue(2);
    expect(screen.getByLabelText('Transcript entries')).toHaveValue(null);
    expect(screen.getByLabelText('Largest image (bytes)')).toHaveValue(1024);
    expect(screen.getByLabelText('Image types')).toHaveValue('image/png\nimage/webp');
    expect(screen.getByLabelText('Audio types')).toHaveValue('');
    expect(screen.getByText(EMPTY_NOTE)).toBeInTheDocument();
    expect(screen.queryByText(NONE_NOTE)).not.toBeInTheDocument();
    expect(request.mock.calls[0]?.[0]).toBe('/api/chat-alt/settings/web-ident');
    expect(getSettings).toHaveBeenCalledWith('web-ident', expect.anything());
  });

  it('says none are set when the door answers 404, and offers no clear and no save', async () => {
    renderSettingsPanel({ getSettings: vi.fn().mockImplementation(NONE_SET) });
    expect(await screen.findByText(NONE_NOTE)).toBeInTheDocument();
    expect(screen.getByText(EMPTY_NOTE)).toBeInTheDocument();
    // The title and the five type lists; the nine numbers.
    expect(screen.getAllByRole('textbox')).toHaveLength(6);
    expect(screen.getAllByRole('spinbutton')).toHaveLength(9);
    expect(screen.queryByRole('button', { name: 'Clear settings' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save settings' })).toBeDisabled();
  });

  it('shows a skeleton while the settings load', async () => {
    renderSettingsPanel({ getSettings: vi.fn().mockReturnValue(new Promise(() => undefined)) });
    await screen.findByRole('heading', { name: 'Settings' });
    expect(document.querySelector('.tai-skeleton')).not.toBeNull();
  });

  it('shows a 401 on the settings read at once, with no retry', async () => {
    const unauthorized = Object.assign(new Error('unauthorized'), {
      name: 'ApiUnauthorizedError',
      status: 401,
    });
    const getSettings = vi.fn().mockRejectedValue(unauthorized);
    renderSettingsPanel({ getSettings });
    expect(await screen.findByRole('alert')).toHaveTextContent('unauthorized');
    expect(getSettings).toHaveBeenCalledTimes(1);
  });

  it('raises a read failure loudly and retries', async () => {
    const user = userEvent.setup();
    const getSettings = vi
      .fn()
      .mockRejectedValueOnce(apiError('settings read boom', 500))
      .mockResolvedValue(OWN_SETTINGS);
    renderSettingsPanel({ getSettings });

    expect(await screen.findByRole('alert')).toHaveTextContent('settings read boom');
    await user.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByLabelText('Page title')).toHaveValue('Acme chat');
  });

  it('shows the unavailable card and makes no request where the channel is not mounted', async () => {
    const { request } = renderSettingsPanel({ getSettings: vi.fn() }, { base: null });
    expect(await screen.findByText('Settings unavailable')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save settings' })).not.toBeInTheDocument();
    expect(request).not.toHaveBeenCalled();
  });
});

describe('ChatSettingsPanel — saving', () => {
  it('says "Settings saved." in a region that stands before it', async () => {
    const user = userEvent.setup();
    renderSettingsPanel({
      getSettings: vi.fn().mockResolvedValue(OWN_SETTINGS),
      replaceSettings: vi.fn().mockResolvedValue(OWN_SETTINGS),
    });

    const save = await screen.findByRole('button', { name: 'Save settings' });
    const standing = screen.getAllByRole('status');
    for (const region of standing) expect(region).toBeEmptyDOMElement();

    await user.click(save);
    expect(standing).toContain(await screen.findByText('Settings saved.'));
  });

  it('keeps the focus on "Save settings" while the save runs and after a refusal', async () => {
    const user = userEvent.setup();
    let refuse = (_error: Error): void => undefined;
    const replaceSettings = vi.fn(
      () =>
        new Promise((_resolve, reject) => {
          refuse = reject;
        }),
    );
    renderSettingsPanel({ getSettings: vi.fn().mockResolvedValue(OWN_SETTINGS), replaceSettings });

    const save = await screen.findByRole('button', { name: 'Save settings' });
    await user.click(save);
    await waitFor(() => {
      expect(save).toHaveTextContent('Saving…');
    });
    expect(save).toHaveFocus();
    expect(save).not.toBeDisabled();
    expect(save).toHaveAttribute('aria-disabled', 'true');
    await user.keyboard('{Enter}');
    expect(replaceSettings).toHaveBeenCalledTimes(1);

    refuse(apiError('settings write boom', 500));
    expect(await screen.findByRole('alert')).toHaveTextContent('settings write boom');
    expect(save).toHaveFocus();
    expect(save).toHaveTextContent('Save settings');
    expect(save).not.toHaveAttribute('aria-disabled');
  });

  it('saves the set inputs, each as its own kind of value, and leaves an emptied one unset', async () => {
    const user = userEvent.setup();
    const saved = {
      page_title: 'Acme chat',
      session_ttl_seconds: 3600,
      media: { max_image_bytes: 1024, audio_mime_allowlist: ['audio/ogg', 'audio/mpeg'] },
    };
    const replaceSettings = vi.fn().mockResolvedValue(saved);
    renderSettingsPanel({ getSettings: vi.fn().mockResolvedValue(OWN_SETTINGS), replaceSettings });

    await user.clear(await screen.findByLabelText('Answer retries'));
    await user.clear(screen.getByLabelText('Image types'));
    await user.type(screen.getByLabelText('Session life (seconds)'), '3600');
    await user.type(
      screen.getByLabelText('Audio types'),
      ' audio/ogg {Enter}{Enter}audio/mpeg{Enter}',
    );
    await user.click(screen.getByRole('button', { name: 'Save settings' }));

    await waitFor(() => {
      expect(replaceSettings).toHaveBeenCalledWith('web-ident', saved);
    });
    expect(
      await screen.findByText('Settings saved.', { selector: '[role="status"]' }),
    ).toBeVisible();
    expect(screen.getByLabelText('Answer retries')).toHaveValue(null);
    expect(screen.getByLabelText('Audio types')).toHaveValue('audio/ogg\naudio/mpeg');
  });

  it('sends no media where no attachment type or size is set', async () => {
    const user = userEvent.setup();
    const replaceSettings = vi.fn().mockResolvedValue({ max_attachments_per_message: 3 });
    renderSettingsPanel({ getSettings: vi.fn().mockImplementation(NONE_SET), replaceSettings });

    await user.type(await screen.findByLabelText('Attachments per message'), '3');
    await user.click(screen.getByRole('button', { name: 'Save settings' }));

    await waitFor(() => {
      expect(replaceSettings).toHaveBeenCalledWith('web-ident', { max_attachments_per_message: 3 });
    });
    expect(await screen.findByRole('button', { name: 'Clear settings' })).toBeInTheDocument();
    expect(screen.queryByText(NONE_NOTE)).not.toBeInTheDocument();
  });

  it('offers no save while every field is empty, a list of blank lines included', async () => {
    const user = userEvent.setup();
    renderSettingsPanel({ getSettings: vi.fn().mockResolvedValue({ page_title: 'Acme chat' }) });

    const title = await screen.findByLabelText('Page title');
    const save = screen.getByRole('button', { name: 'Save settings' });
    expect(save).toBeEnabled();
    await user.clear(title);
    expect(save).toBeDisabled();
    await user.type(screen.getByLabelText('Video types'), ' {Enter} ');
    expect(save).toBeDisabled();
    await user.type(screen.getByLabelText('Video types'), 'video/mp4');
    expect(save).toBeEnabled();
  });

  it("shows each of a refused save's field errors on its own field until it is edited", async () => {
    const user = userEvent.setup();
    const replaceSettings = vi
      .fn()
      .mockRejectedValue(
        apiError(
          'invalid request body: session_ttl_seconds: Input should be greater than 0; media.max_image_bytes: Input should be a valid integer',
          422,
        ),
      );
    renderSettingsPanel({ getSettings: vi.fn().mockResolvedValue(OWN_SETTINGS), replaceSettings });

    await user.click(await screen.findByRole('button', { name: 'Save settings' }));

    const session = screen.getByLabelText('Session life (seconds)');
    await waitFor(() => {
      expect(session).toHaveAccessibleDescription(/Input should be greater than 0/);
    });
    expect(screen.getByLabelText('Largest image (bytes)')).toHaveAccessibleDescription(
      /Input should be a valid integer/,
    );
    expect(screen.getAllByRole('alert')).toHaveLength(2);

    await user.type(session, '5');
    expect(session).not.toHaveAttribute('aria-invalid');
    expect(screen.getAllByRole('alert')).toHaveLength(1);
  });

  it.each([
    [
      'a refusal of the lists together, which names no field',
      apiError('entries must be on the document allowlist', 422),
    ],
    ['any other failure', apiError('settings store boom', 500)],
  ])('raises a failed save loudly (%s)', async (_label, error) => {
    const user = userEvent.setup();
    renderSettingsPanel({
      getSettings: vi.fn().mockResolvedValue(OWN_SETTINGS),
      replaceSettings: vi.fn().mockRejectedValue(error),
    });

    await user.click(await screen.findByRole('button', { name: 'Save settings' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(error.message);
  });
});

describe('ChatSettingsPanel — the attachments', () => {
  const MEDIA = {
    max_image_bytes: 1,
    max_audio_bytes: 2,
    max_video_bytes: 3,
    max_document_bytes: 4,
    image_mime_allowlist: ['image/webp', 'image/png'],
    audio_mime_allowlist: ['audio/ogg'],
    video_mime_allowlist: ['video/mp4'],
    document_mime_allowlist: ['text/plain', 'application/pdf'],
    document_none_sniff_mime_allowlist: ['text/plain'],
  };

  it('are read from and saved into the media member, each list in its own order', async () => {
    const user = userEvent.setup();
    const replaceSettings = vi.fn().mockResolvedValue({ media: MEDIA });
    renderSettingsPanel({
      getSettings: vi.fn().mockResolvedValue({ media: MEDIA }),
      replaceSettings,
    });

    expect(await screen.findByLabelText('Largest image (bytes)')).toHaveValue(1);
    expect(screen.getByLabelText('Largest audio file (bytes)')).toHaveValue(2);
    expect(screen.getByLabelText('Largest video (bytes)')).toHaveValue(3);
    expect(screen.getByLabelText('Largest document (bytes)')).toHaveValue(4);
    expect(screen.getByLabelText('Image types')).toHaveValue('image/webp\nimage/png');
    expect(screen.getByLabelText('Audio types')).toHaveValue('audio/ogg');
    expect(screen.getByLabelText('Video types')).toHaveValue('video/mp4');
    expect(screen.getByLabelText('Document types')).toHaveValue('text/plain\napplication/pdf');
    expect(screen.getByLabelText('Document types accepted unidentified')).toHaveValue('text/plain');
    await user.click(screen.getByRole('button', { name: 'Save settings' }));
    await waitFor(() => {
      expect(replaceSettings).toHaveBeenCalledWith('web-ident', { media: MEDIA });
    });
  });

  it('say of a list stored with no item that none is accepted, and send it back as it is', async () => {
    const user = userEvent.setup();
    const media = { image_mime_allowlist: [] };
    const replaceSettings = vi.fn().mockResolvedValue({ media });
    renderSettingsPanel({
      getSettings: vi.fn().mockResolvedValue({ page_title: 'Acme chat', media }),
      replaceSettings,
    });

    const images = await screen.findByLabelText('Image types');
    expect(images).toHaveValue('');
    expect(images).toHaveAccessibleDescription(/None accepted$/);
    expect(screen.getAllByText('None accepted')).toHaveLength(1);
    await user.clear(screen.getByLabelText('Page title'));
    await user.click(screen.getByRole('button', { name: 'Save settings' }));
    await waitFor(() => {
      expect(replaceSettings).toHaveBeenCalledWith('web-ident', { media });
    });
  });

  it('leave a list unset that was stored with no item, given one and then emptied', async () => {
    const user = userEvent.setup();
    const replaceSettings = vi.fn().mockResolvedValue({ page_title: 'Acme chat' });
    renderSettingsPanel({
      getSettings: vi
        .fn()
        .mockResolvedValue({ page_title: 'Acme chat', media: { image_mime_allowlist: [] } }),
      replaceSettings,
    });

    const images = await screen.findByLabelText('Image types');
    await user.type(images, 'image/png');
    await user.clear(images);
    expect(screen.queryByText('None accepted')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Save settings' }));
    await waitFor(() => {
      expect(replaceSettings).toHaveBeenCalledWith('web-ident', { page_title: 'Acme chat' });
    });
  });
});

describe('ChatSettingsPanel — a text that is no number', () => {
  it('holds the save and is said on its field once it is left', async () => {
    const replaceSettings = vi.fn();
    renderSettingsPanel({ getSettings: vi.fn().mockResolvedValue(OWN_SETTINGS), replaceSettings });

    const size = await screen.findByLabelText('Largest image (bytes)');
    const save = screen.getByRole('button', { name: 'Save settings' });
    expect(save).not.toHaveAttribute('aria-disabled');
    typeNoNumber(size);
    expect(save).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(save);
    expect(replaceSettings).not.toHaveBeenCalled();
    fireEvent.blur(size);
    expect(screen.getByRole('alert')).toHaveTextContent('Enter a number');
  });

  it('leaves its box with a clear, though the box held no value before', async () => {
    const user = userEvent.setup();
    renderSettingsPanel({
      getSettings: vi.fn().mockResolvedValue({ page_title: 'Acme chat' }),
      clearSettings: vi.fn().mockResolvedValue({ status: 'cleared' }),
    });

    const size = await screen.findByLabelText<HTMLInputElement>('Largest image (bytes)');
    typeNoNumber(size);
    fireEvent.blur(size);
    expect(screen.getByRole('alert')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Clear settings' }));
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'Clear settings' }));

    expect(await screen.findByText(NONE_NOTE)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByLabelText<HTMLInputElement>('Largest image (bytes)').validity.badInput).toBe(
      false,
    );
    await user.type(screen.getByLabelText('Page title'), 'Acme');
    expect(screen.getByRole('button', { name: 'Save settings' })).not.toHaveAttribute(
      'aria-disabled',
    );
  });
});

describe('ChatSettingsPanel — a change made while a save runs', () => {
  it('stays, is not said to be saved, and holds the clear until the save ends', async () => {
    const user = userEvent.setup();
    let answer: (stored: unknown) => void = () => undefined;
    const replaceSettings = vi.fn().mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    renderSettingsPanel({ getSettings: vi.fn().mockResolvedValue(OWN_SETTINGS), replaceSettings });

    await user.click(await screen.findByRole('button', { name: 'Save settings' }));
    const clear = screen.getByRole('button', { name: 'Clear settings' });
    expect(clear).toBeDisabled();
    await user.type(screen.getByLabelText('Page title'), ' two');
    answer(OWN_SETTINGS);

    await waitFor(() => {
      expect(clear).toBeEnabled();
    });
    expect(screen.getByLabelText('Page title')).toHaveValue('Acme chat two');
    expect(screen.queryByText('Settings saved.')).not.toBeInTheDocument();
  });
});

describe('ChatSettingsPanel — clearing', () => {
  it('clears the settings after a confirm and empties every input', async () => {
    const user = userEvent.setup();
    const clearSettings = vi.fn().mockResolvedValue({ status: 'cleared' });
    renderSettingsPanel({ getSettings: vi.fn().mockResolvedValue(OWN_SETTINGS), clearSettings });

    await user.click(await screen.findByRole('button', { name: 'Clear settings' }));
    const dialog = await screen.findByRole('dialog', { name: 'Clear the settings' });
    expect(
      within(dialog).getByText("This chat will use the installation's values again."),
    ).toBeInTheDocument();
    expect(clearSettings).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole('button', { name: 'Clear settings' }));

    expect(await screen.findByText(NONE_NOTE)).toBeInTheDocument();
    expect(clearSettings).toHaveBeenCalledWith('web-ident');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByLabelText('Page title')).toHaveValue('');
    expect(screen.getByLabelText('Image types')).toHaveValue('');
  });

  it('shows a failed clear in the dialog and keeps the settings', async () => {
    const user = userEvent.setup();
    const clearSettings = vi.fn().mockRejectedValue(apiError('clear boom', 500));
    renderSettingsPanel({ getSettings: vi.fn().mockResolvedValue(OWN_SETTINGS), clearSettings });

    await user.click(await screen.findByRole('button', { name: 'Clear settings' }));
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'Clear settings' }));

    expect(await within(dialog).findByRole('alert')).toHaveTextContent('clear boom');
    expect(screen.getByLabelText('Page title')).toHaveValue('Acme chat');
  });

  it('names the write in a failed clear whose reply carries a roll', async () => {
    const user = userEvent.setup();
    const clearSettings = vi.fn().mockRejectedValue(withFailedRoll(apiError('clear boom', 500)));
    renderSettingsPanel({ getSettings: vi.fn().mockResolvedValue(OWN_SETTINGS), clearSettings });

    await user.click(await screen.findByRole('button', { name: 'Clear settings' }));
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'Clear settings' }));

    expect(await within(dialog).findByText('clear boom')).toBeInTheDocument();
    expect(within(dialog).getByText('clear settings')).toBeInTheDocument();
  });
});

describe('ChatSettingsPanel — what the caller may write', () => {
  it.each([
    ['neither write to a reader', ['GET'], { save: false, clear: false }],
    ['the save alone to a caller who may only save', ['GET', 'PUT'], { save: true, clear: false }],
    [
      'the clear alone to a caller who may only clear',
      ['GET', 'DELETE'],
      { save: false, clear: true },
    ],
  ])('offers %s', async (_label, methods, offered) => {
    renderSettingsPanel(
      { getSettings: vi.fn().mockResolvedValue(OWN_SETTINGS) },
      {
        base: '/api/chat-alt',
        projection: scopedProjection({ '/api/chat-alt/settings/{identity}': methods }),
      },
    );
    expect(await screen.findByLabelText('Page title')).toHaveValue('Acme chat');
    expect(screen.queryByRole('button', { name: 'Save settings' }) !== null).toBe(offered.save);
    expect(screen.queryByRole('button', { name: 'Clear settings' }) !== null).toBe(offered.clear);
  });
});
