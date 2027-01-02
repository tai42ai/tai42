import { act, cleanup, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { mountRoot, okUpdate, reactions, stubFetch } from '@/form-reaction.test-support';
import { formQuestion, renderCard } from '@/question-card.test-support';
import type { DisplayBlock, FormPage, JsonSchema } from '@/transcript-model';

/** A reaction door refusal carrying the platform `{error}` envelope. */
function doorError(status: number, error: string): Response {
  return { ok: false, status, text: async () => JSON.stringify({ error }) } as Response;
}

/** A display block with every optional field explicit (as the parser yields it). */
function block(partial: Partial<DisplayBlock> & { kind: DisplayBlock['kind'] }): DisplayBlock {
  return { text: null, src: null, alt: null, slot: null, ...partial };
}

/** A promise a case resolves by hand, so two reaction round-trips can be made to
 * settle in a chosen order regardless of the order they were fired. */
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

/** Drain the microtask queue enough times for a settled reaction round-trip
 * (fetch → read body → apply) to run all its continuations. */
async function flushMicrotasks(): Promise<void> {
  await act(async () => {
    for (let i = 0; i < 10; i += 1) await Promise.resolve();
  });
}

afterEach(() => {
  cleanup();
  document.getElementById('root')?.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

beforeEach(() => {
  mountRoot();
});

describe('SchemaFormAnswer reactions', () => {
  it('rounds-trips a field_changed reaction to the plugin door and applies the display update', async () => {
    const user = userEvent.setup();
    const fetchMock = stubFetch(okUpdate({ display: { total: 42 } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: { qty: { type: 'string', title: 'Qty' } },
    };
    const pages: readonly FormPage[] = [
      {
        title: '',
        elements: [block({ kind: 'body', slot: 'total' }), { kind: 'field', name: 'qty' }],

        kind: 'input',
        buttonLabel: null,
      },
    ];
    renderCard(formQuestion(schema, null, pages, reactions({ fieldChanged: ['qty'] })));

    await user.type(screen.getByRole('textbox'), 'x');

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalled();
    });
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/channels/web/questions/int-1/react');
    expect(init.method).toBe('POST');
    const body = JSON.parse(init.body as string) as {
      identity: unknown;
      event: unknown;
      values: unknown;
    };
    expect(body.identity).toBe('site-alpha');
    expect(body.event).toEqual({ kind: 'field_changed', field: 'qty' });
    expect(body.values).toEqual({ qty: 'x' });
    // The returned display slot is filled — a computed total, shown without a reload.
    await waitFor(() => {
      expect(screen.getByTestId('form-slot-total')).toHaveTextContent('42');
    });
  });

  it('shows the required sentence for a required field a reaction cleared', async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ values: { qty: null } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: { qty: { type: 'string', title: 'Qty' } },
      required: ['qty'],
    };
    const { onAnswer } = renderCard(
      formQuestion(schema, null, null, reactions({ fieldChanged: ['qty'] })),
    );

    await user.type(screen.getByRole('textbox'), 'x');
    await waitFor(() => {
      expect(screen.getByRole('textbox')).toHaveValue('');
    });
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(screen.getByText('This field is required')).toBeInTheDocument();
    });
    expect(screen.queryByText('must not be null')).not.toBeInTheDocument();
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it('answers without an optional field a reaction cleared', async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ values: { note: null } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        qty: { type: 'string', title: 'Qty' },
        note: { type: 'string', title: 'Note' },
      },
    };
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        { values: { note: 'hi' }, options: {} },
        null,
        reactions({ fieldChanged: ['qty'] }),
      ),
    );

    await user.type(screen.getByRole('textbox', { name: 'Qty' }), 'x');
    await waitFor(() => {
      expect(screen.getByRole('textbox', { name: 'Note' })).toHaveValue('');
    });
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswer).toHaveBeenCalledWith('int-1', { qty: 'x' });
    });
  });

  it('replaces a field choice list from a reaction update', async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ options: { colour: [{ value: 'g', label: 'Green' }] } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        qty: { type: 'string', title: 'Qty' },
        colour: { type: 'string', title: 'Colour' },
      },
    };
    renderCard(
      formQuestion(
        schema,
        { values: {}, options: { colour: [{ value: 'r', label: 'Red' }] } },
        null,
        reactions({ fieldChanged: ['qty'], choices: ['colour'] }),
      ),
    );

    expect(screen.getByRole('radio', { name: 'Red' })).toBeInTheDocument();
    await user.type(screen.getByRole('textbox'), 'x');

    // The reaction's choice list REPLACES the send's: Green in, Red gone.
    await waitFor(() => {
      expect(screen.getByRole('radio', { name: 'Green' })).toBeInTheDocument();
    });
    expect(screen.queryByRole('radio', { name: 'Red' })).not.toBeInTheDocument();
  });

  it('clears a picked choice the replaced list no longer offers, so the visitor picks again', async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ options: { colour: [{ value: 'g', label: 'Green' }] } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        qty: { type: 'string', title: 'Qty' },
        colour: { type: 'string', title: 'Colour' },
      },
      required: ['colour'],
    };
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        { values: {}, options: { colour: [{ value: 'r', label: 'Red' }] } },
        null,
        reactions({ fieldChanged: ['qty'], choices: ['colour'] }),
      ),
    );

    await user.click(screen.getByRole('radio', { name: 'Red' }));
    await user.type(screen.getByRole('textbox', { name: 'Qty' }), 'x');
    await waitFor(() => {
      expect(screen.getByRole('radio', { name: 'Green' })).toBeInTheDocument();
    });

    // Red is gone from the list, so nothing is picked.
    expect(screen.getByRole('radio', { name: 'Green' })).not.toBeChecked();
    await user.click(screen.getByRole('button', { name: 'Answer' }));
    await waitFor(() => {
      expect(screen.getByText('This field is required')).toBeInTheDocument();
    });
    expect(screen.queryByText('must be one of the allowed values')).not.toBeInTheDocument();
    expect(onAnswer).not.toHaveBeenCalled();

    await user.click(screen.getByRole('radio', { name: 'Green' }));
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswer).toHaveBeenCalledWith('int-1', { qty: 'x', colour: 'g' });
    });
  });

  it("posts a reaction's choice that is outside the schema's own enum", async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ options: { colour: [{ value: 'g', label: 'Green' }] } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        qty: { type: 'string', title: 'Qty' },
        colour: { type: 'string', title: 'Colour', enum: ['r'] },
      },
    };
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        { values: {}, options: { colour: [{ value: 'r', label: 'Red' }] } },
        null,
        reactions({ fieldChanged: ['qty'], choices: ['colour'] }),
      ),
    );

    await user.type(screen.getByRole('textbox'), 'x');
    await waitFor(() => {
      expect(screen.getByRole('radio', { name: 'Green' })).toBeInTheDocument();
    });
    await user.click(screen.getByRole('radio', { name: 'Green' }));
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswer).toHaveBeenCalledWith('int-1', { qty: 'x', colour: 'g' });
    });
  });

  it("posts a submit reaction's set value and drops a choice its replaced list no longer offers", async () => {
    const user = userEvent.setup();
    stubFetch(
      okUpdate({
        values: { colour: 'g' },
        options: {
          colour: [{ value: 'g', label: 'Green' }],
          size: [{ value: 'm', label: 'Medium' }],
        },
      }),
    );
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        colour: { type: 'string', title: 'Colour', enum: ['r'] },
        size: { type: 'string', title: 'Size' },
      },
    };
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        {
          values: { colour: 'r', size: 's' },
          options: {
            colour: [{ value: 'r', label: 'Red' }],
            size: [{ value: 's', label: 'Small' }],
          },
        },
        null,
        reactions({ submitted: true, choices: ['colour', 'size'] }),
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswer).toHaveBeenCalledWith('int-1', { colour: 'g' });
    });
  });

  it('posts an optional choice a submit reaction no longer offers as unfilled', async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ options: { colour: [{ value: 'g', label: 'Green' }] } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        qty: { type: 'string', title: 'Qty' },
        colour: { type: 'string', title: 'Colour' },
      },
    };
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        { values: { qty: 'x', colour: 'r' }, options: { colour: [{ value: 'r', label: 'Red' }] } },
        null,
        reactions({ submitted: true, choices: ['colour'] }),
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswer).toHaveBeenCalledWith('int-1', { qty: 'x' });
    });
  });

  it('holds the form on a required choice a submit reaction no longer offers', async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ options: { colour: [{ value: 'g', label: 'Green' }] } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: { colour: { type: 'string', title: 'Colour' } },
      required: ['colour'],
    };
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        { values: { colour: 'r' }, options: { colour: [{ value: 'r', label: 'Red' }] } },
        null,
        reactions({ submitted: true, choices: ['colour'] }),
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(screen.getByText('This field is required')).toBeInTheDocument();
    });
    expect(screen.queryByText('must be one of the allowed values')).not.toBeInTheDocument();
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it("advances a step past a reaction's choice that is outside the schema's own enum", async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ options: { colour: [{ value: 'g', label: 'Green' }] } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        qty: { type: 'string', title: 'Qty' },
        colour: { type: 'string', title: 'Colour', enum: ['r'] },
        note: { type: 'string', title: 'Note' },
      },
    };
    const pages: readonly FormPage[] = [
      {
        title: 'Pick',
        elements: [
          { kind: 'field', name: 'qty' },
          { kind: 'field', name: 'colour' },
        ],
        kind: 'input',
        buttonLabel: null,
      },
      {
        title: 'Say',
        elements: [{ kind: 'field', name: 'note' }],
        kind: 'input',
        buttonLabel: null,
      },
    ];
    renderCard(
      formQuestion(
        schema,
        { values: {}, options: { colour: [{ value: 'r', label: 'Red' }] } },
        pages,
        reactions({ fieldChanged: ['qty'], choices: ['colour'] }),
      ),
    );

    await user.type(screen.getByRole('textbox'), 'x');
    await waitFor(() => {
      expect(screen.getByRole('radio', { name: 'Green' })).toBeInTheDocument();
    });
    await user.click(screen.getByRole('radio', { name: 'Green' }));
    await user.click(screen.getByRole('button', { name: 'Next' }));

    expect(await screen.findByRole('textbox', { name: 'Note' })).toBeInTheDocument();
  });

  it('holds the form open when a submitted reaction returns per-field errors', async () => {
    const user = userEvent.setup();
    const fetchMock = stubFetch(okUpdate({ errors: { note: 'too short' } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: { note: { type: 'string', title: 'Note' } },
    };
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        { values: { note: 'hi' }, options: {} },
        null,
        reactions({ submitted: true }),
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalled();
    });
    const body = JSON.parse(
      (fetchMock.mock.calls[0] as [string, RequestInit])[1].body as string,
    ) as {
      event: unknown;
    };
    expect(body.event).toEqual({ kind: 'submitted' });
    await waitFor(() => {
      expect(screen.getByText('too short')).toBeInTheDocument();
    });
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it('submits the answer once a submitted reaction accepts it', async () => {
    const user = userEvent.setup();
    const fetchMock = stubFetch(okUpdate({}));
    const schema: JsonSchema = {
      type: 'object',
      properties: { note: { type: 'string', title: 'Note' } },
    };
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        { values: { note: 'hi' }, options: {} },
        null,
        reactions({ submitted: true }),
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswer).toHaveBeenCalledWith('int-1', { note: 'hi' });
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('answers without an optional field the submitted reaction cleared', async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ values: { note: null } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        qty: { type: 'string', title: 'Qty' },
        note: { type: 'string', title: 'Note' },
      },
    };
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        { values: { qty: 'x', note: 'hello' }, options: {} },
        null,
        reactions({ submitted: true }),
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswer).toHaveBeenCalledTimes(1);
    });
    expect(onAnswer).toHaveBeenCalledWith('int-1', { qty: 'x' });
  });

  it('holds the form open with the required sentence when the submitted reaction clears a required field', async () => {
    const user = userEvent.setup();
    const fetchMock = stubFetch(okUpdate({ values: { qty: null } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: { qty: { type: 'string', title: 'Qty' } },
      required: ['qty'],
    };
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        { values: { qty: 'x' }, options: {} },
        null,
        reactions({ submitted: true }),
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(screen.getByText('This field is required')).toBeInTheDocument();
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('textbox')).toHaveValue('');
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it('turns back to the page of a required field the submitted reaction cleared', async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ values: { first: null } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        first: { type: 'string', title: 'First' },
        second: { type: 'string', title: 'Second' },
      },
      required: ['first'],
    };
    const pages: readonly FormPage[] = [
      {
        title: 'One',
        elements: [{ kind: 'field', name: 'first' }],
        kind: 'input',
        buttonLabel: null,
      },
      {
        title: 'Two',
        elements: [{ kind: 'field', name: 'second' }],
        kind: 'input',
        buttonLabel: null,
      },
    ];
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        { values: { first: 'a', second: 'b' }, options: {} },
        pages,
        reactions({ submitted: true }),
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Next' }));
    await waitFor(() => {
      expect(screen.getByText('Step 2 of 2').closest('p')).toHaveTextContent('Step 2 of 2 · Two');
    });
    await user.click(screen.getByRole('button', { name: 'Submit' }));

    await waitFor(() => {
      expect(screen.getByText('Step 1 of 2').closest('p')).toHaveTextContent('Step 1 of 2 · One');
    });
    expect(screen.getByText('This field is required')).toBeInTheDocument();
    expect(onAnswer).not.toHaveBeenCalled();
  });

  /** Three one-field steps over the text fields `first`, `second` and `third`. */
  const STEPS_SCHEMA: JsonSchema = {
    type: 'object',
    properties: {
      first: { type: 'string', title: 'First' },
      second: { type: 'string', title: 'Second' },
      third: { type: 'string', title: 'Third' },
    },
  };
  const STEPS: readonly FormPage[] = ['first', 'second', 'third'].map((name) => ({
    title: name,
    elements: [{ kind: 'field', name }],
    kind: 'input',
    buttonLabel: null,
  }));

  it('turns to the first page holding a field a submitted reaction refused', async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ errors: { third: 'Too long', second: 'Already taken' } }));
    const { onAnswer } = renderCard(
      formQuestion(STEPS_SCHEMA, null, STEPS, reactions({ submitted: true })),
    );
    await user.click(screen.getByRole('button', { name: 'Next' }));
    await user.click(screen.getByRole('button', { name: 'Next' }));
    expect(screen.getByText('Step 3 of 3')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Submit' }));

    expect(await screen.findByText('Step 2 of 3')).toBeInTheDocument();
    expect(screen.getByText('Already taken')).toBeInTheDocument();
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it('turns to the first page holding a field a page_advanced reaction refused', async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ errors: { first: 'Already taken' } }));
    renderCard(formQuestion(STEPS_SCHEMA, null, STEPS, reactions({ pageAdvanced: ['second'] })));
    await user.click(screen.getByRole('button', { name: 'Next' }));
    expect(screen.getByText('Step 2 of 3')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Next' }));

    expect(await screen.findByText('Step 1 of 3')).toBeInTheDocument();
    expect(screen.getByText('Already taken')).toBeInTheDocument();
  });

  it('answers with a value the submitted reaction set', async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ values: { note: 'normalised' } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: { note: { type: 'string', title: 'Note' } },
    };
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        { values: { note: 'raw' }, options: {} },
        null,
        reactions({ submitted: true }),
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswer).toHaveBeenCalledTimes(1);
    });
    expect(onAnswer).toHaveBeenCalledWith('int-1', { note: 'normalised' });
  });

  it('rounds-trips a page_advanced reaction before turning the step', async () => {
    const user = userEvent.setup();
    const fetchMock = stubFetch(okUpdate({ values: { second: 'filled' } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        first: { type: 'string', title: 'First' },
        second: { type: 'string', title: 'Second' },
      },
    };
    const pages: readonly FormPage[] = [
      {
        title: 'One',
        elements: [{ kind: 'field', name: 'first' }],
        kind: 'input',
        buttonLabel: null,
      },
      {
        title: 'Two',
        elements: [{ kind: 'field', name: 'second' }],
        kind: 'input',
        buttonLabel: null,
      },
    ];
    renderCard(formQuestion(schema, null, pages, reactions({ pageAdvanced: ['One'] })));

    await user.type(screen.getByRole('textbox'), 'a');
    await user.click(screen.getByRole('button', { name: 'Next' }));

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalled();
    });
    const body = JSON.parse(
      (fetchMock.mock.calls[0] as [string, RequestInit])[1].body as string,
    ) as {
      event: unknown;
    };
    expect(body.event).toEqual({ kind: 'page_advanced', page: 'One' });
    // The step turned, and the reaction's value landed on the next step's field.
    await waitFor(() => {
      expect(screen.getByText('Step 2 of 2').closest('p')).toHaveTextContent('Step 2 of 2 · Two');
    });
    expect(screen.getByRole('textbox')).toHaveValue('filled');
  });

  it('holds the step on the required sentence when a page_advanced reaction withdraws its pick', async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ options: { colour: [{ value: 'g', label: 'Green' }] } }));
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        colour: { type: 'string', title: 'Colour' },
        note: { type: 'string', title: 'Note' },
      },
      required: ['colour'],
    };
    const pages: readonly FormPage[] = [
      {
        title: 'One',
        elements: [{ kind: 'field', name: 'colour' }],
        kind: 'input',
        buttonLabel: null,
      },
      {
        title: 'Two',
        elements: [{ kind: 'field', name: 'note' }],
        kind: 'input',
        buttonLabel: null,
      },
    ];
    renderCard(
      formQuestion(
        schema,
        { values: { colour: 'r' }, options: { colour: [{ value: 'r', label: 'Red' }] } },
        pages,
        reactions({ pageAdvanced: ['One'], submitted: true, choices: ['colour'] }),
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Next' }));

    await waitFor(() => {
      expect(screen.getByText('This field is required')).toBeInTheDocument();
    });
    expect(screen.getByText('Step 1 of 2').closest('p')).toHaveTextContent('Step 1 of 2 · One');
    expect(screen.getByRole('radio', { name: 'Green' })).toBeInTheDocument();
  });

  it('surfaces a failed reaction loudly and does not apply a stale value', async () => {
    const user = userEvent.setup();
    stubFetch(doorError(400, 'the form helper timed out'));
    const schema: JsonSchema = {
      type: 'object',
      properties: { qty: { type: 'string', title: 'Qty' } },
    };
    renderCard(formQuestion(schema, null, null, reactions({ fieldChanged: ['qty'] })));

    await user.type(screen.getByRole('textbox'), 'x');

    await waitFor(() => {
      expect(screen.getByTestId('form-reaction-error')).toBeInTheDocument();
    });
  });

  it('surfaces a malformed reaction update loudly', async () => {
    const user = userEvent.setup();
    stubFetch(okUpdate({ values: 'not-an-object' }));
    const schema: JsonSchema = {
      type: 'object',
      properties: { qty: { type: 'string', title: 'Qty' } },
    };
    renderCard(formQuestion(schema, null, null, reactions({ fieldChanged: ['qty'] })));

    await user.type(screen.getByRole('textbox'), 'x');

    await waitFor(() => {
      expect(screen.getByTestId('form-reaction-error')).toHaveTextContent(
        'Sorry, this form could not be updated right now.',
      );
    });
  });

  it('surfaces a missing reaction endpoint loudly rather than guessing a door', async () => {
    const user = userEvent.setup();
    document.getElementById('root')?.removeAttribute('data-reaction-endpoint');
    stubFetch(okUpdate({}));
    const schema: JsonSchema = {
      type: 'object',
      properties: { qty: { type: 'string', title: 'Qty' } },
    };
    renderCard(formQuestion(schema, null, null, reactions({ fieldChanged: ['qty'] })));

    await user.type(screen.getByRole('textbox'), 'x');

    await waitFor(() => {
      expect(screen.getByTestId('form-reaction-error')).toHaveTextContent(
        'Sorry, this form could not be updated right now.',
      );
    });
  });

  it('a static form (no reactions) never calls the reaction door', async () => {
    const user = userEvent.setup();
    const fetchMock = stubFetch(okUpdate({}));
    const { onAnswer } = renderCard(
      formQuestion(
        { type: 'object', properties: { note: { type: 'string', title: 'Note' } } },
        { values: { note: 'hi' }, options: {} },
        null,
        null,
      ),
    );

    await user.type(screen.getByRole('textbox'), 'y');
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswer).toHaveBeenCalled();
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('applies only the latest reaction when an older response resolves after a newer one', async () => {
    const user = userEvent.setup();
    // Two reaction doors held open by hand: the first fired (older) and the second
    // fired (newer). The test resolves the NEWER one first and the OLDER one last.
    const older = deferred<Response>();
    const newer = deferred<Response>();
    const fetchMock = vi.fn().mockReturnValueOnce(older.promise).mockReturnValueOnce(newer.promise);
    vi.stubGlobal('fetch', fetchMock);
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        qty: { type: 'string', title: 'Qty' },
        colour: { type: 'string', title: 'Colour' },
      },
    };
    const pages: readonly FormPage[] = [
      {
        title: '',
        elements: [
          block({ kind: 'body', slot: 'total' }),
          { kind: 'field', name: 'qty' },
          { kind: 'field', name: 'colour' },
        ],

        kind: 'input',
        buttonLabel: null,
      },
    ];
    renderCard(
      formQuestion(
        schema,
        { values: {}, options: { colour: [{ value: 'r', label: 'Red' }] } },
        pages,
        reactions({ fieldChanged: ['qty'], choices: ['colour'] }),
      ),
    );

    // Two field changes fire two reactions, both still in flight: the first keystroke
    // captures the older sequence, the second the newer.
    await user.type(screen.getByRole('textbox'), 'a');
    await user.type(screen.getByRole('textbox'), 'b');
    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledTimes(2);
    });

    // The NEWER response lands first and its update is applied.
    newer.resolve(
      okUpdate({
        display: { total: 'newer' },
        options: { colour: [{ value: 'n', label: 'Newer' }] },
      }),
    );
    await waitFor(() => {
      expect(screen.getByTestId('form-slot-total')).toHaveTextContent('newer');
    });
    expect(screen.getByRole('radio', { name: 'Newer' })).toBeInTheDocument();

    // The OLDER response lands LATER and must be DISCARDED — a superseded round-trip
    // never overwrites the latest the visitor already sees.
    older.resolve(
      okUpdate({
        display: { total: 'older' },
        options: { colour: [{ value: 'o', label: 'Older' }] },
      }),
    );
    await flushMicrotasks();
    expect(screen.getByTestId('form-slot-total')).toHaveTextContent('newer');
    expect(screen.getByRole('radio', { name: 'Newer' })).toBeInTheDocument();
    expect(screen.queryByText('older')).not.toBeInTheDocument();
    expect(screen.queryByRole('radio', { name: 'Older' })).not.toBeInTheDocument();
  });
});

describe('SchemaFormAnswer display + review', () => {
  it('renders a page heading and body display blocks', () => {
    const schema: JsonSchema = {
      type: 'object',
      properties: { note: { type: 'string', title: 'Note' } },
    };
    const pages: readonly FormPage[] = [
      {
        title: '',
        elements: [
          block({ kind: 'heading', text: 'Welcome' }),
          block({ kind: 'body', text: 'Please fill in' }),
          { kind: 'field', name: 'note' },
        ],

        kind: 'input',
        buttonLabel: null,
      },
    ];
    renderCard(formQuestion(schema, null, pages, null));

    expect(screen.getByText('Welcome')).toBeInTheDocument();
    expect(screen.getByText('Please fill in')).toBeInTheDocument();
  });

  it('renders a sourced display image and degrades a source-less one to its alt text', () => {
    const schema: JsonSchema = {
      type: 'object',
      properties: { note: { type: 'string', title: 'Note' } },
    };
    const pages: readonly FormPage[] = [
      {
        title: '',
        elements: [
          block({ kind: 'image', src: 'https://example.com/a.png', alt: 'A shot' }),
          block({ kind: 'image', alt: 'Only alt' }),
          { kind: 'field', name: 'note' },
        ],

        kind: 'input',
        buttonLabel: null,
      },
    ];
    renderCard(formQuestion(schema, null, pages, null));

    // The sourced image renders through the scheme-gated image; the source-less one
    // degrades to its alt text as body rather than a broken image.
    expect(screen.getByRole('img', { name: 'A shot' })).toBeInTheDocument();
    expect(screen.getByText('Only alt')).toBeInTheDocument();
  });

  it('renders a review step readback of entered values', async () => {
    const user = userEvent.setup();
    const schema: JsonSchema = {
      type: 'object',
      properties: { name: { type: 'string', title: 'Name' } },
    };
    const pages: readonly FormPage[] = [
      {
        title: 'Fill',
        elements: [{ kind: 'field', name: 'name' }],
        kind: 'input',
        buttonLabel: null,
      },
      { title: 'Review', elements: [], kind: 'review', buttonLabel: null },
    ];
    renderCard(formQuestion(schema, { values: { name: 'Ada' }, options: {} }, pages, null));

    await user.click(screen.getByRole('button', { name: 'Next' }));

    const review = await screen.findByTestId('form-review');
    expect(review).toHaveTextContent('Name');
    expect(review).toHaveTextContent('Ada');
  });

  it('hides a field whose visibleWhen predicate is unmet and shows it once met', async () => {
    const user = userEvent.setup();
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        trigger: { type: 'string', title: 'Trigger' },
        dependent: {
          type: 'string',
          title: 'Dependent',
          visibleWhen: { field: 'trigger', equals: 'go' },
        },
      },
    };
    renderCard(formQuestion(schema, null, null, null));

    expect(screen.queryByText('Dependent')).not.toBeInTheDocument();
    await user.type(screen.getByRole('textbox', { name: 'Trigger' }), 'go');
    await waitFor(() => {
      expect(screen.getByText('Dependent')).toBeInTheDocument();
    });
  });

  it('hides a field with its controller, on its page and in the review', async () => {
    const user = userEvent.setup();
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        trigger: { type: 'string', title: 'Trigger' },
        middle: {
          type: 'string',
          title: 'Middle',
          visibleWhen: { field: 'trigger', equals: 'go' },
        },
        last: { type: 'string', title: 'Last', visibleWhen: { field: 'middle', equals: 'on' } },
      },
    };
    const pages: readonly FormPage[] = [
      {
        title: 'Fill',
        elements: ['trigger', 'middle', 'last'].map((name) => ({ kind: 'field', name })),
        kind: 'input',
        buttonLabel: null,
      },
      { title: 'Review', elements: [], kind: 'review', buttonLabel: null },
    ];
    renderCard(
      formQuestion(
        schema,
        { values: { trigger: 'go', middle: 'on', last: 'x' }, options: {} },
        pages,
        null,
      ),
    );
    expect(screen.getByRole('textbox', { name: 'Last' })).toBeInTheDocument();

    await user.type(screen.getByRole('textbox', { name: 'Trigger' }), 'ne');

    expect(screen.queryByRole('textbox', { name: 'Middle' })).not.toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: 'Last' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Next' }));
    const review = await screen.findByTestId('form-review');
    expect(review).toHaveTextContent('Trigger');
    expect(review).not.toHaveTextContent('Last');
  });
});

describe('SchemaFormAnswer text slots', () => {
  const schema: JsonSchema = {
    type: 'object',
    properties: { total: { type: 'string', title: 'Total' } },
  };
  const pages: readonly FormPage[] = [
    {
      title: '',
      elements: [
        block({ kind: 'body', slot: 'total', text: 'Not counted yet' }),
        { kind: 'field', name: 'total' },
      ],

      kind: 'input',
      buttonLabel: null,
    },
  ];

  it("shows the block's own text, never a send-data value named like the slot", () => {
    renderCard(
      formQuestion(
        schema,
        { values: { total: 'typed by hand' }, options: {} },
        pages,
        reactions({ fieldChanged: ['total'] }),
      ),
    );

    expect(screen.getByTestId('form-slot-total')).toHaveTextContent('Not counted yet');
  });
});

describe('SchemaFormAnswer image slots', () => {
  const schema: JsonSchema = {
    type: 'object',
    properties: { qty: { type: 'string', title: 'Qty' } },
  };

  /** One page carrying the `chart` image slot, with or without a starting source. */
  function chartPage(src: string | null): readonly FormPage[] {
    return [
      {
        title: '',
        elements: [
          block({ kind: 'image', slot: 'chart', src, alt: 'Chart' }),
          { kind: 'field', name: 'qty' },
        ],

        kind: 'input',
        buttonLabel: null,
      },
    ];
  }

  /** A fetch stub answering each reaction round-trip with the next update in turn. */
  function stubUpdates(...updates: Record<string, unknown>[]): void {
    const fetchMock = vi.fn();
    for (const update of updates) fetchMock.mockResolvedValueOnce(okUpdate(update));
    vi.stubGlobal('fetch', fetchMock);
  }

  it("draws a reaction's picture in place of the block's own source", async () => {
    const user = userEvent.setup();
    stubUpdates({ display: { chart: 'https://a.example/2.png' } });
    renderCard(
      formQuestion(
        schema,
        null,
        chartPage('https://a.example/1.png'),
        reactions({ fieldChanged: ['qty'] }),
      ),
    );
    expect(screen.getByRole('img', { name: 'Chart' })).toHaveAttribute(
      'src',
      'https://a.example/1.png',
    );

    await user.type(screen.getByRole('textbox'), 'x');

    await waitFor(() => {
      expect(screen.getByRole('img', { name: 'Chart' })).toHaveAttribute(
        'src',
        'https://a.example/2.png',
      );
    });
    expect(screen.getByTestId('form-slot-chart')).toBe(screen.getByRole('img', { name: 'Chart' }));
  });

  it("draws a served picture, the block's own and a reaction's, under the deployment's root", async () => {
    document.getElementById('root')?.remove();
    mountRoot('/platform');
    const user = userEvent.setup();
    const own = `/api/interactions/media/${'A'.repeat(43)}`;
    const reacted = `/api/interactions/media/${'B'.repeat(43)}`;
    stubUpdates({ display: { chart: reacted } });
    renderCard(formQuestion(schema, null, chartPage(own), reactions({ fieldChanged: ['qty'] })));
    expect(screen.getByRole('img', { name: 'Chart' })).toHaveAttribute('src', `/platform${own}`);

    await user.type(screen.getByRole('textbox'), 'x');

    await waitFor(() => {
      expect(screen.getByRole('img', { name: 'Chart' })).toHaveAttribute(
        'src',
        `/platform${reacted}`,
      );
    });
  });

  it('turns a source-less slot from its alt text into the picture, and back on null', async () => {
    const user = userEvent.setup();
    stubUpdates({ display: { chart: 'https://a.example/2.png' } }, { display: { chart: null } });
    renderCard(formQuestion(schema, null, chartPage(null), reactions({ fieldChanged: ['qty'] })));
    expect(screen.getByText('Chart')).toBeInTheDocument();
    expect(screen.queryByRole('img')).not.toBeInTheDocument();

    await user.type(screen.getByRole('textbox'), 'x');
    await waitFor(() => {
      expect(screen.getByRole('img', { name: 'Chart' })).toHaveAttribute(
        'src',
        'https://a.example/2.png',
      );
    });

    await user.type(screen.getByRole('textbox'), 'y');
    await waitFor(() => {
      expect(screen.queryByRole('img')).not.toBeInTheDocument();
    });
    expect(screen.getByText('Chart')).toBeInTheDocument();
  });

  it('refuses an update whose image value is not an https source, keeping the first picture', async () => {
    const user = userEvent.setup();
    stubUpdates({ display: { chart: 'http://a.example/2.png' } });
    renderCard(
      formQuestion(
        schema,
        null,
        chartPage('https://a.example/1.png'),
        reactions({ fieldChanged: ['qty'] }),
      ),
    );

    await user.type(screen.getByRole('textbox'), 'x');

    await waitFor(() => {
      expect(screen.getByTestId('form-reaction-error')).toHaveTextContent(
        'Sorry, this form could not be updated right now. Please try again.',
      );
    });
    expect(screen.getByRole('img', { name: 'Chart' })).toHaveAttribute(
      'src',
      'https://a.example/1.png',
    );
  });

  it('never draws a send-data value named like an image slot', () => {
    renderCard(
      formQuestion(
        schema,
        { values: { chart: 'https://a.example/9.png' }, options: {} },
        chartPage(null),
        reactions({ fieldChanged: ['qty'] }),
      ),
    );

    expect(screen.queryByRole('img')).not.toBeInTheDocument();
    expect(screen.getByText('Chart')).toBeInTheDocument();
  });
});
