import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { FORM_SCHEMA, formQuestion, question, renderCard } from '@/question-card.test-support';
import type { FormPage, JsonSchema } from '@/transcript-model';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('SchemaFormAnswer', () => {
  it('builds and sends the object for the schema-driven form format', async () => {
    const user = userEvent.setup();
    const { onAnswer, onAnswered } = renderCard(question('form'));

    await user.type(screen.getByRole('textbox'), 'ship it');
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswered).toHaveBeenCalled();
    });
    expect(onAnswer).toHaveBeenCalledWith('int-1', { note: 'ship it' });
  });

  it('prefills a form value from the per-send data and submits it', async () => {
    const user = userEvent.setup();
    const { onAnswer, onAnswered } = renderCard(
      formQuestion(FORM_SCHEMA, { values: { note: 'hello' }, options: {} }, null),
    );

    // The known value is shown filled in from first render.
    expect(screen.getByRole('textbox')).toHaveValue('hello');
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswered).toHaveBeenCalled();
    });
    expect(onAnswer).toHaveBeenCalledWith('int-1', { note: 'hello' });
  });

  it('renders a per-send option list as a labelled select and posts the chosen value', async () => {
    const user = userEvent.setup();
    const schema: JsonSchema = {
      type: 'object',
      properties: { colour: { type: 'string', title: 'Colour' } },
    };
    const { onAnswer, onAnswered } = renderCard(
      formQuestion(
        schema,
        {
          values: {},
          options: {
            colour: [
              { value: 'r', label: 'Red' },
              { value: 'b', label: 'Blue' },
            ],
          },
        },
        null,
      ),
    );

    // Labels are shown; the values ride the submission.
    expect(screen.getByRole('radio', { name: 'Red' })).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: 'Blue' })).toBeInTheDocument();
    await user.click(screen.getByRole('radio', { name: 'Blue' }));
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswered).toHaveBeenCalled();
    });
    expect(onAnswer).toHaveBeenCalledWith('int-1', { colour: 'b' });
  });

  it("posts a per-send choice that replaces the schema's own enum", async () => {
    const user = userEvent.setup();
    const schema: JsonSchema = {
      type: 'object',
      properties: { colour: { type: 'string', title: 'Colour', enum: ['r'] } },
    };
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        { values: {}, options: { colour: [{ value: 'g', label: 'Green' }] } },
        null,
      ),
    );

    await user.click(screen.getByRole('radio', { name: 'Green' }));
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswer).toHaveBeenCalledWith('int-1', { colour: 'g' });
    });
  });

  it("advances a step past a per-send choice that replaces the schema's own enum", async () => {
    const user = userEvent.setup();
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        colour: { type: 'string', title: 'Colour', enum: ['r'] },
        note: { type: 'string', title: 'Note' },
      },
    };
    const pages: readonly FormPage[] = [
      {
        title: 'Pick',
        elements: [{ kind: 'field', name: 'colour' }],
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
    const { onAnswer } = renderCard(
      formQuestion(
        schema,
        { values: {}, options: { colour: [{ value: 'g', label: 'Green' }] } },
        pages,
      ),
    );

    await user.click(screen.getByRole('radio', { name: 'Green' }));
    await user.click(screen.getByRole('button', { name: 'Next' }));
    await user.type(await screen.findByRole('textbox', { name: 'Note' }), 'hi');
    await user.click(screen.getByRole('button', { name: 'Submit' }));

    await waitFor(() => {
      expect(onAnswer).toHaveBeenCalledWith('int-1', { colour: 'g', note: 'hi' });
    });
  });

  it("draws a page's display elements in their place among its fields", () => {
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        first: { type: 'string', title: 'First' },
        second: { type: 'string', title: 'Second' },
      },
    };
    const pages: readonly FormPage[] = [
      {
        title: 'Both',
        elements: [
          { kind: 'heading', text: 'Top', src: null, alt: null, slot: null },
          { kind: 'field', name: 'first' },
          { kind: 'body', text: 'Between', src: null, alt: null, slot: null },
          { kind: 'field', name: 'second' },
        ],
        kind: 'input',
        buttonLabel: null,
      },
    ];
    renderCard(formQuestion(schema, null, pages));

    const top = screen.getByText('Top');
    const first = screen.getByRole('textbox', { name: 'First' });
    const between = screen.getByText('Between');
    const second = screen.getByRole('textbox', { name: 'Second' });
    const follows = (a: Node, b: Node): boolean =>
      (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
    expect(follows(top, first)).toBe(true);
    expect(follows(first, between)).toBe(true);
    expect(follows(between, second)).toBe(true);
  });

  it("folds an option's second line onto its option text as 'label — description'", () => {
    const schema: JsonSchema = {
      type: 'object',
      properties: { colour: { type: 'string', title: 'Colour' } },
    };
    renderCard(
      formQuestion(
        schema,
        {
          values: {},
          options: { colour: [{ value: 'r', label: 'Red', description: 'Warm tone' }] },
        },
        null,
      ),
    );

    expect(screen.getByRole('radio', { name: 'Red — Warm tone' })).toBeInTheDocument();
  });

  it('renders an option with no second line as just its label', () => {
    const schema: JsonSchema = {
      type: 'object',
      properties: { colour: { type: 'string', title: 'Colour' } },
    };
    renderCard(
      formQuestion(
        schema,
        { values: {}, options: { colour: [{ value: 'r', label: 'Red' }] } },
        null,
      ),
    );

    expect(screen.getByRole('radio', { name: 'Red' })).toBeInTheDocument();
  });

  it('draws the hint of a field whose choices are sent from the schema description', () => {
    const schema: JsonSchema = {
      type: 'object',
      properties: { colour: { type: 'string', title: 'Colour', description: 'Pick a tone' } },
    };
    renderCard(
      formQuestion(
        schema,
        { values: {}, options: { colour: [{ value: 'r', label: 'Red' }] } },
        null,
      ),
    );

    const hint = document.querySelector('.tai-field-hint');
    expect(hint).not.toBeNull();
    expect(hint).toHaveTextContent('Pick a tone');
  });

  it('renders no hint and no fold for a blank field or option second line', () => {
    const schema: JsonSchema = {
      type: 'object',
      properties: { colour: { type: 'string', title: 'Colour', description: '   ' } },
    };
    renderCard(
      formQuestion(
        schema,
        { values: {}, options: { colour: [{ value: 'r', label: 'Red', description: '   ' }] } },
        null,
      ),
    );

    // A whitespace-only second line is dropped on both surfaces: no hint paragraph, and the
    // option text is the bare label with no trailing em dash.
    expect(document.querySelector('.tai-field-hint')).toBeNull();
    expect(screen.getByRole('radio', { name: 'Red' })).toBeInTheDocument();
  });

  it('renders a format:date property as a native date input and posts the ISO value', async () => {
    const user = userEvent.setup();
    const schema: JsonSchema = {
      type: 'object',
      properties: { day: { type: 'string', format: 'date', title: 'Day' } },
    };
    const { onAnswer, onAnswered } = renderCard(
      formQuestion(schema, { values: { day: '2024-01-15' }, options: {} }, null),
    );

    // `format: date` renders the native date control, prefilled with the ISO value.
    const dateInput = document.querySelector('input[type="date"]');
    expect(dateInput).not.toBeNull();
    expect(dateInput).toHaveValue('2024-01-15');
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswered).toHaveBeenCalled();
    });
    expect(onAnswer).toHaveBeenCalledWith('int-1', { day: '2024-01-15' });
  });

  it("starts a date range END's picker at its START's date and follows the START", async () => {
    const user = userEvent.setup();
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        from: { type: 'string', format: 'date', title: 'From' },
        to: { type: 'string', format: 'date', title: 'To', rangeStart: 'from' },
      },
    };
    renderCard(formQuestion(schema, { values: { from: '2024-03-10' }, options: {} }, null));

    const [fromInput, toInput] = document.querySelectorAll('input[type="date"]');
    expect(toInput).toHaveAttribute('min', '2024-03-10');

    await user.clear(fromInput as HTMLInputElement);
    await user.type(fromInput as HTMLInputElement, '2024-04-02');
    expect(toInput).toHaveAttribute('min', '2024-04-02');
  });

  it('renders time and date-time properties as native pickers and posts an instant with its offset', async () => {
    vi.stubEnv('TZ', 'Asia/Jerusalem');
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        at: { type: 'string', format: 'time', title: 'At' },
        stamp: { type: 'string', format: 'date-time', title: 'Stamp' },
      },
    };
    const { onAnswer } = renderCard(formQuestion(schema, null, null));

    expect(screen.getByLabelText('At')).toHaveAttribute('type', 'time');
    const stamp = screen.getByLabelText('Stamp');
    expect(stamp).toHaveAttribute('type', 'datetime-local');
    fireEvent.change(screen.getByLabelText('At'), { target: { value: '08:15' } });
    fireEvent.change(stamp, { target: { value: '2026-07-01T09:30' } });
    await userEvent.click(screen.getByRole('button', { name: 'Answer' }));

    await waitFor(() => {
      expect(onAnswer).toHaveBeenCalledWith('int-1', {
        at: '08:15',
        stamp: '2026-07-01T09:30:00+03:00',
      });
    });
    vi.unstubAllEnvs();
  });

  it('draws a long sent list as a select and a short one as radios, each choice by its name', () => {
    const schema: JsonSchema = {
      type: 'object',
      properties: {
        size: { type: 'string', title: 'Size' },
        colour: { type: 'string', title: 'Colour' },
      },
    };
    const long = [1, 2, 3, 4, 5, 6].map((n) => ({
      value: `v${String(n)}`,
      label: `Name ${String(n)}`,
    }));
    renderCard(
      formQuestion(
        schema,
        { values: { size: 'v2' }, options: { size: long, colour: [{ value: 'r', label: 'Red' }] } },
        null,
      ),
    );

    expect(screen.getByRole('combobox', { name: 'Size' })).toHaveTextContent('Name 2');
    expect(screen.getByRole('radio', { name: 'Red' })).toBeInTheDocument();
  });

  it('keeps a long sent list as radios where the field asks for them', () => {
    const schema: JsonSchema = {
      type: 'object',
      properties: { size: { type: 'string', title: 'Size', control: 'radio' } },
    };
    const long = [1, 2, 3, 4, 5, 6].map((n) => ({
      value: `v${String(n)}`,
      label: `Name ${String(n)}`,
    }));
    renderCard(formQuestion(schema, { values: {}, options: { size: long } }, null));

    expect(screen.getAllByRole('radio')).toHaveLength(6);
  });

  it('steps through pages and submits the union of every step', async () => {
    const user = userEvent.setup();
    const schema: JsonSchema = {
      type: 'object',
      properties: { first: { type: 'string' }, second: { type: 'string' } },
    };
    const pages: readonly FormPage[] = [
      {
        title: 'Your name',
        elements: [{ kind: 'field', name: 'first' }],
        kind: 'input',
        buttonLabel: null,
      },
      {
        title: 'Your note',
        elements: [{ kind: 'field', name: 'second' }],
        kind: 'input',
        buttonLabel: null,
      },
    ];
    const { onAnswer, onAnswered } = renderCard(formQuestion(schema, null, pages));

    // Step 1: the progress line and only the first page's field.
    expect(screen.getByText('Step 1 of 2').closest('p')).toHaveTextContent(
      'Step 1 of 2 · Your name',
    );
    await user.type(screen.getByRole('textbox'), 'Ada');
    await user.click(screen.getByRole('button', { name: 'Next' }));

    // Step 2: progress advances, Back appears, the button becomes Submit.
    expect(screen.getByText('Step 2 of 2').closest('p')).toHaveTextContent(
      'Step 2 of 2 · Your note',
    );
    expect(screen.getByRole('button', { name: 'Back' })).toBeInTheDocument();
    await user.type(screen.getByRole('textbox'), 'ship it');
    await user.click(screen.getByRole('button', { name: 'Submit' }));

    await waitFor(() => {
      expect(onAnswered).toHaveBeenCalled();
    });
    expect(onAnswer).toHaveBeenCalledWith('int-1', { first: 'Ada', second: 'ship it' });
  });

  it("draws each stepped page's own button_label in place of the generic Next/Submit", async () => {
    const user = userEvent.setup();
    const schema: JsonSchema = {
      type: 'object',
      properties: { first: { type: 'string' }, second: { type: 'string' } },
    };
    const pages: readonly FormPage[] = [
      {
        title: 'Your name',
        elements: [{ kind: 'field', name: 'first' }],

        kind: 'input',
        buttonLabel: 'Continue',
      },
      {
        title: 'Your note',
        elements: [{ kind: 'field', name: 'second' }],

        kind: 'input',
        buttonLabel: 'Send it all',
      },
    ];
    const { onAnswer, onAnswered } = renderCard(formQuestion(schema, null, pages));

    // Step 1 advances with the page's own label, not the generic 'Next'.
    expect(screen.queryByRole('button', { name: 'Next' })).not.toBeInTheDocument();
    await user.type(screen.getByRole('textbox'), 'Ada');
    await user.click(screen.getByRole('button', { name: 'Continue' }));

    // The last step submits with its own label, not the generic 'Submit'.
    expect(screen.queryByRole('button', { name: 'Submit' })).not.toBeInTheDocument();
    await user.type(screen.getByRole('textbox'), 'ship it');
    await user.click(screen.getByRole('button', { name: 'Send it all' }));

    await waitFor(() => {
      expect(onAnswered).toHaveBeenCalled();
    });
    expect(onAnswer).toHaveBeenCalledWith('int-1', { first: 'Ada', second: 'ship it' });
  });

  it("draws a single page's button_label in place of the terminal default", () => {
    const schema: JsonSchema = {
      type: 'object',
      properties: { note: { type: 'string' } },
    };
    const pages: readonly FormPage[] = [
      {
        title: '',
        elements: [{ kind: 'field', name: 'note' }],
        kind: 'input',
        buttonLabel: 'Send it all',
      },
    ];
    renderCard(formQuestion(schema, null, pages));

    expect(screen.getByRole('button', { name: 'Send it all' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Answer' })).not.toBeInTheDocument();
  });

  it('falls back to the generic Next and terminal label when a page sets no button_label', async () => {
    const user = userEvent.setup();
    const schema: JsonSchema = {
      type: 'object',
      properties: { first: { type: 'string' }, second: { type: 'string' } },
    };
    const pages: readonly FormPage[] = [
      {
        title: 'Your name',
        elements: [{ kind: 'field', name: 'first' }],
        kind: 'input',
        buttonLabel: null,
      },
      {
        title: 'Your note',
        elements: [{ kind: 'field', name: 'second' }],
        kind: 'input',
        buttonLabel: null,
      },
    ];
    renderCard(formQuestion(schema, null, pages));

    await user.click(screen.getByRole('button', { name: 'Next' }));
    expect(screen.getByRole('button', { name: 'Submit' })).toBeInTheDocument();
  });

  it('moves focus to the shown step first control on Next and on Back', async () => {
    const user = userEvent.setup();
    const schema: JsonSchema = {
      type: 'object',
      properties: { first: { type: 'string' }, second: { type: 'string' } },
    };
    const pages: readonly FormPage[] = [
      {
        title: 'Your name',
        elements: [{ kind: 'field', name: 'first' }],
        kind: 'input',
        buttonLabel: null,
      },
      {
        title: 'Your note',
        elements: [{ kind: 'field', name: 'second' }],
        kind: 'input',
        buttonLabel: null,
      },
    ];
    renderCard(formQuestion(schema, null, pages));

    // Next: focus lands on the second step's control, not on the now-hidden first one.
    await user.click(screen.getByRole('button', { name: 'Next' }));
    const stepTwoInput = screen.getByRole('textbox');
    await waitFor(() => {
      expect(stepTwoInput).toHaveFocus();
    });

    // Back: focus lands on the first step's control.
    await user.click(screen.getByRole('button', { name: 'Back' }));
    const stepOneInput = screen.getByRole('textbox');
    await waitFor(() => {
      expect(stepOneInput).toHaveFocus();
    });
  });
});
