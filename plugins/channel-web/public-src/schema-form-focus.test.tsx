import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, assert, beforeEach, describe, expect, it, vi } from 'vitest';

import { ChatApiError } from '@/api';
import { FormCard, type FormCardItem } from '@/form-card';
import { mountRoot, okUpdate, reactions } from '@/form-reaction.test-support';
import { FORM_SCHEMA, formQuestion, renderCard } from '@/question-card.test-support';
import type { FormPage, JsonSchema } from '@/transcript-model';

beforeEach(() => {
  mountRoot();
});

afterEach(() => {
  cleanup();
  document.getElementById('root')?.remove();
  vi.unstubAllGlobals();
});

/** Let a reaction's round-trip (fetch, read the body, apply) run to its end. */
async function settle(): Promise<void> {
  await act(async () => {
    for (let turn = 0; turn < 20; turn += 1) await Promise.resolve();
  });
}

/** A reaction door that returns the named field as it was sent. */
function echoField(name: string): void {
  vi.stubGlobal(
    'fetch',
    vi.fn((_url: string, init: RequestInit) => {
      const { values } = JSON.parse(init.body as string) as { values: Record<string, unknown> };
      return Promise.resolve(okUpdate({ values: { [name]: values[name] } }));
    }),
  );
}

/** A promise a case settles by hand. */
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((accept, refuse) => {
    resolve = accept;
    reject = refuse;
  });
  return { promise, resolve, reject };
}

const TAGS: JsonSchema = {
  type: 'object',
  properties: { tags: { type: 'array', title: 'Tags', items: { type: 'string' } } },
};
const LABELS: JsonSchema = {
  type: 'object',
  properties: {
    labels: { type: 'object', additionalProperties: { type: 'string', title: 'Text' } },
  },
};
const FILES: JsonSchema = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', 'x-tai42-attachment': true } },
  },
};

describe('a list or map field of a form keeps the focus', () => {
  it('while its item is typed and each reaction returns the list', async () => {
    const user = userEvent.setup();
    echoField('tags');
    renderCard(
      formQuestion(
        TAGS,
        { values: { tags: [''] }, options: {} },
        null,
        reactions({ fieldChanged: ['tags'] }),
      ),
    );
    const item = screen.getByRole('textbox');
    await user.click(item);
    for (const key of ['a', 'b', 'c']) {
      await user.keyboard(key);
      await settle();
    }
    expect(item).toHaveFocus();
    expect(item).toHaveValue('abc');
  });

  it('while its map entry is typed and each reaction returns the map', async () => {
    const user = userEvent.setup();
    echoField('labels');
    renderCard(
      formQuestion(
        LABELS,
        { values: { labels: { first: '', second: '2' } }, options: {} },
        null,
        reactions({ fieldChanged: ['labels'] }),
      ),
    );
    const [entry] = screen.getAllByRole('textbox', { name: /^Text/ });
    assert.exists(entry);
    await user.click(entry);
    for (const key of ['a', 'b', 'c']) {
      await user.keyboard(key);
      await settle();
    }
    expect(entry).toHaveFocus();
    expect(entry).toHaveValue('abc');
  });

  it.each([
    [1, ['a', 'b', 'c'], 'Remove Item 1'],
    [3, ['a', 'b', 'c'], 'Remove Item 2'],
    [1, ['a'], 'Add item'],
  ])('when item %i of %j is removed by Enter', async (position, tags, next) => {
    const user = userEvent.setup();
    renderCard(formQuestion(TAGS, { values: { tags }, options: {} }, null));
    screen.getByRole('button', { name: `Remove Item ${String(position)}` }).focus();
    await user.keyboard('{Enter}');
    expect(screen.queryAllByRole('textbox')).toHaveLength(tags.length - 1);
    expect(screen.getByRole('button', { name: next })).toHaveFocus();
  });

  it('when a map entry is removed by Enter', async () => {
    const user = userEvent.setup();
    renderCard(
      formQuestion(LABELS, { values: { labels: { first: '1', second: '2' } }, options: {} }, null),
    );
    screen.getByRole('button', { name: 'Remove entry 2' }).focus();
    await user.keyboard('{Enter}');
    expect(screen.getByRole('button', { name: 'Remove entry 1' })).toHaveFocus();
  });
});

it('a list whose items carry the attachment mark takes typed text', async () => {
  const user = userEvent.setup();
  const { onAnswer } = renderCard(formQuestion(FILES, null, null));
  await user.click(screen.getByRole('button', { name: 'Add item' }));
  await user.type(screen.getByRole('textbox', { name: /^Item 1/ }), 'abc');
  await user.click(screen.getByRole('button', { name: 'Answer' }));
  await waitFor(() => {
    expect(onAnswer).toHaveBeenCalledWith('int-1', { files: ['abc'] });
  });
});

/** jsdom keeps the focus on a natively disabled control, where a browser drops it, so that
 * attribute is checked on its own. */
function expectHeld(button: HTMLElement): void {
  expect(button).toHaveFocus();
  expect(button).not.toBeDisabled();
  expect(button).toHaveAttribute('aria-disabled', 'true');
  expect(button).toHaveTextContent('Sending your answer…');
}

function formItem(overrides: Partial<FormCardItem> = {}): FormCardItem {
  return {
    kind: 'form',
    id: 'f1',
    text: 'Fill this in',
    schema: FORM_SCHEMA,
    token: 'tok-1',
    media: null,
    location: null,
    formData: null,
    pages: null,
    wording: null,
    ts: new Date().toISOString(),
    ...overrides,
  };
}

describe('the submit button of a form keeps the focus', () => {
  it('through its submit reaction and the send, and after a refusal', async () => {
    const user = userEvent.setup();
    const reaction = deferred<Response>();
    const answer = deferred<undefined>();
    const onAnswer = vi.fn(() => answer.promise);
    vi.stubGlobal(
      'fetch',
      vi.fn(() => reaction.promise),
    );
    renderCard(formQuestion(FORM_SCHEMA, null, null, reactions({ submitted: true })), { onAnswer });
    const submit = screen.getByRole('button', { name: 'Answer' });

    await user.click(submit);
    expectHeld(submit);
    expect(onAnswer).not.toHaveBeenCalled();

    reaction.resolve(okUpdate({}));
    await settle();
    expectHeld(submit);
    await user.keyboard('{Enter}');
    expect(onAnswer).toHaveBeenCalledTimes(1);

    await act(async () => {
      answer.reject(new ChatApiError('That answer was not accepted.', 400, null));
    });
    expect(submit).toHaveFocus();
    expect(submit).not.toHaveAttribute('aria-disabled');
    expect(submit).toHaveTextContent('Answer');
  });

  it('on the step a failed check turns back to', async () => {
    const user = userEvent.setup();
    const step = (title: string, name: string): FormPage => ({
      title,
      elements: [{ kind: 'field', name }],
      kind: 'input',
      buttonLabel: null,
    });
    const schema: JsonSchema = {
      type: 'object',
      properties: { qty: { type: 'string' }, note: { type: 'string' } },
      required: ['qty'],
    };
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(okUpdate({ values: { qty: null } })));
    renderCard(
      formQuestion(
        schema,
        { values: { qty: '1' }, options: {} },
        [step('First', 'qty'), step('Second', 'note')],
        reactions({ submitted: true }),
      ),
    );
    await user.click(screen.getByRole('button', { name: 'Next' }));
    await user.click(screen.getByRole('button', { name: 'Submit' }));
    expect(await screen.findByText(/Step 1 of 2/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Next' })).toHaveFocus();
  });

  it('on the card when the refusal withdraws the form', async () => {
    const user = userEvent.setup();
    const onSubmitForm = vi.fn().mockRejectedValue(new ChatApiError('form not found', 404, null));
    const { container } = render(
      <FormCard item={formItem()} onSubmitForm={onSubmitForm} locked={false} />,
    );
    await user.click(screen.getByRole('button', { name: 'Send' }));
    expect(await screen.findByText('This question is no longer available.')).toBeInTheDocument();
    await waitFor(() => {
      expect(container.querySelector('.tcw-form')).toHaveFocus();
    });
  });
});

it('a field reaction holds the submit button without the sending word', async () => {
  const user = userEvent.setup();
  const reaction = deferred<Response>();
  vi.stubGlobal(
    'fetch',
    vi.fn(() => reaction.promise),
  );
  renderCard(formQuestion(FORM_SCHEMA, null, null, reactions({ fieldChanged: ['note'] })));
  await user.type(screen.getByRole('textbox'), 'a');
  const submit = screen.getByRole('button', { name: 'Answer' });
  expect(submit).toHaveAttribute('aria-disabled', 'true');
  expect(submit).not.toHaveAttribute('disabled');
  reaction.resolve(okUpdate({}));
  await waitFor(() => {
    expect(submit).not.toHaveAttribute('aria-disabled');
  });
});
