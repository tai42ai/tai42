import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ChatApiError } from '@/api';
import { FormCard } from '@/form-card';
import { mountRoot, okUpdate, reactions } from '@/form-reaction.test-support';
import { formQuestion, renderCard } from '@/question-card.test-support';
import type { FormPage, FormPrefill, JsonSchema, ReactionEventKind } from '@/transcript-model';

const NOTE: JsonSchema = {
  type: 'object',
  properties: { note: { type: 'string', title: 'Note' } },
};
const NOTE_IS_ONE = { values: { note: 'one' }, options: {} };

/** Run every continuation of a settled round-trip. */
async function settle(): Promise<void> {
  await act(async () => {
    for (let turn = 0; turn < 20; turn += 1) await Promise.resolve();
  });
}

let waiting: { kind: ReactionEventKind; answer: (response: Response) => void }[] = [];

/** Answer the oldest reaction of `kind` still waiting at the door. */
async function land(kind: ReactionEventKind, response: Response = okUpdate({})): Promise<void> {
  const index = waiting.findIndex((one) => one.kind === kind);
  const [found] = index === -1 ? [] : waiting.splice(index, 1);
  if (found === undefined) throw new Error(`no ${kind} reaction is waiting`);
  found.answer(response);
  await settle();
}

const helperDown = (): Response =>
  ({
    ok: false,
    status: 400,
    text: () => Promise.resolve(JSON.stringify({ error: 'helper down' })),
  }) as Response;

function renderAsklessCard(
  schema: JsonSchema,
  formData: FormPrefill | null,
  onSubmitForm: () => Promise<void>,
): void {
  render(
    <FormCard
      item={{
        kind: 'form',
        id: 'f1',
        text: 'Fill this in',
        schema,
        token: 'tok-1',
        media: null,
        location: null,
        formData,
        pages: null,
        wording: null,
        ts: new Date().toISOString(),
      }}
      onSubmitForm={onSubmitForm}
      locked={false}
    />,
  );
}

const step = (title: string, name: string): FormPage => ({
  title,
  elements: [{ kind: 'field', name }],
  kind: 'input',
  buttonLabel: null,
});

beforeEach(() => {
  mountRoot();
  waiting = [];
  vi.stubGlobal(
    'fetch',
    vi.fn((_url: string, init: RequestInit) => {
      const { event } = JSON.parse(init.body as string) as { event: { kind: ReactionEventKind } };
      return new Promise<Response>((answer) => {
        waiting.push({ kind: event.kind, answer });
      });
    }),
  );
});

afterEach(() => {
  cleanup();
  document.getElementById('root')?.remove();
  vi.unstubAllGlobals();
});

describe('a submit press on its way', () => {
  function renderNote(overrides = {}) {
    return renderCard(
      formQuestion(NOTE, NOTE_IS_ONE, null, reactions({ submitted: true, fieldChanged: ['note'] })),
      overrides,
    );
  }

  it('takes no edit, keeps its sending word and posts the pressed value once', async () => {
    const user = userEvent.setup();
    let accept = (): void => undefined;
    const onAnswer = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          accept = resolve;
        }),
    );
    renderNote({ onAnswer });
    const field = screen.getByRole('textbox');
    const submit = screen.getByRole('button', { name: 'Answer' });

    await user.click(submit);
    await user.type(field, '2');
    expect(field).toHaveValue('one');
    expect(field).toBeDisabled();
    expect(waiting.map((one) => one.kind)).toEqual(['submitted']);
    expect(submit).toHaveTextContent('Sending your answer…');

    await land('submitted');
    await user.type(field, '2');
    await user.click(submit);
    expect(field).toHaveValue('one');
    expect(submit).toHaveTextContent('Sending your answer…');
    expect(onAnswer.mock.calls).toEqual([['int-1', { note: 'one' }]]);

    accept();
    await settle();
    expect(field).toBeEnabled();
  });

  it('shows the refusal its reaction returns and frees the fields', async () => {
    const user = userEvent.setup();
    const { onAnswer } = renderNote();
    const field = screen.getByRole('textbox');

    await user.click(screen.getByRole('button', { name: 'Answer' }));
    await user.type(field, '2');
    await land('submitted', okUpdate({ errors: { note: 'too short' } }));
    expect(screen.getByText('too short')).toBeInTheDocument();
    expect(onAnswer).not.toHaveBeenCalled();

    await user.type(field, '2');
    expect(field).toHaveValue('one2');
  });

  it('frees the fields after a failed reaction and after a refused post', async () => {
    const user = userEvent.setup();
    renderNote({
      onAnswer: vi.fn().mockRejectedValue(new ChatApiError('That was not accepted.', 400, null)),
    });
    const field = screen.getByRole('textbox');
    const submit = screen.getByRole('button', { name: 'Answer' });

    await user.click(submit);
    expect(field).toBeDisabled();
    await land('submitted', helperDown());
    expect(screen.getByRole('alert')).toBeInTheDocument();
    expect(field).toBeEnabled();

    await user.click(submit);
    expect(field).toBeDisabled();
    await land('submitted');
    expect(screen.getByText('That was not accepted.')).toBeInTheDocument();
    expect(field).toBeEnabled();
  });

  it('holds the fields of an ask-less card during its send alone', async () => {
    const user = userEvent.setup();
    let accept = (): void => undefined;
    const onSubmitForm = () =>
      new Promise<void>((resolve) => {
        accept = resolve;
      });
    renderAsklessCard(NOTE, NOTE_IS_ONE, onSubmitForm);
    const field = screen.getByRole('textbox');
    expect(field).toBeEnabled();
    await user.click(screen.getByRole('button', { name: 'Send' }));
    expect(field).toBeDisabled();
    accept();
    await settle();
    expect(field).toBeEnabled();
  });
});

it('a field reaction leaves the fields free', async () => {
  const user = userEvent.setup();
  renderCard(formQuestion(NOTE, NOTE_IS_ONE, null, reactions({ fieldChanged: ['note'] })));
  const field = screen.getByRole('textbox');
  await user.type(field, '2');
  expect(waiting.map((one) => one.kind)).toEqual(['field_changed']);
  await user.type(field, '3');
  expect(field).toHaveValue('one23');
});

describe('a "Next" press on its way', () => {
  const STEPS: JsonSchema = {
    type: 'object',
    properties: {
      note: { type: 'string', title: 'Note' },
      second: { type: 'string', title: 'Second' },
      third: { type: 'string', title: 'Third' },
    },
  };
  function renderSteps(): void {
    renderCard(
      formQuestion(
        STEPS,
        NOTE_IS_ONE,
        [step('One', 'note'), step('Two', 'second'), step('Three', 'third')],
        reactions({ pageAdvanced: ['One'], fieldChanged: ['note'] }),
      ),
    );
  }

  it('takes no edit and no second press, and turns one step', async () => {
    const user = userEvent.setup();
    renderSteps();
    const next = screen.getByRole('button', { name: 'Next' });

    await user.click(next);
    await user.type(screen.getByRole('textbox', { name: 'Note' }), '2');
    await user.click(next);
    expect(waiting.map((one) => one.kind)).toEqual(['page_advanced']);

    await land('page_advanced');
    expect(screen.getByText(/Step 2 of 3/)).toBeInTheDocument();
    const second = screen.getByRole('textbox', { name: 'Second' });
    expect(second).toBeEnabled();
    expect(second).toHaveFocus();
  });

  it('keeps the focus on "Next" while its reaction runs and after a refusal', async () => {
    const user = userEvent.setup();
    renderSteps();
    const next = screen.getByRole('button', { name: 'Next' });

    await user.click(next);
    expect(next).toHaveFocus();
    // jsdom keeps the focus on a natively disabled control, where a browser drops it.
    expect(next).not.toBeDisabled();
    expect(next).toHaveAttribute('aria-disabled', 'true');
    await user.keyboard('{Enter}');
    expect(waiting).toHaveLength(1);

    await land('page_advanced', okUpdate({ errors: { note: 'too short' } }));
    expect(screen.getByText('too short')).toBeInTheDocument();
    expect(next).toHaveFocus();
    expect(next).not.toHaveAttribute('aria-disabled');
    expect(screen.getByRole('textbox', { name: 'Note' })).toBeEnabled();
  });
});

describe('a form with a file field', () => {
  const FILE_AND_NOTE: JsonSchema = {
    type: 'object',
    properties: {
      file: {
        type: 'string',
        title: 'File',
        contentEncoding: 'base64',
        contentMediaType: 'text/plain',
      },
      note: { type: 'string', title: 'Note' },
    },
  };

  let reads: (() => void)[] = [];

  /** Reads a file as `hello`, once the case ends the read. */
  class HeldFileReader {
    result: string | null = null;
    onload: (() => void) | null = null;
    readAsDataURL(): void {
      reads.push(() => {
        this.result = 'data:text/plain;base64,aGVsbG8=';
        this.onload?.();
      });
    }
  }

  beforeEach(() => {
    reads = [];
    vi.stubGlobal('FileReader', HeldFileReader);
  });

  async function endReads(): Promise<void> {
    for (const end of reads.splice(0)) end();
    await settle();
  }

  function dropFile(): void {
    fireEvent.drop(screen.getByText(/Drag & drop a file here/), {
      dataTransfer: {
        types: ['Files'],
        files: [new File(['hello'], 'a.txt', { type: 'text/plain' })],
      },
    });
  }

  it('takes no file dropped after the submit press', async () => {
    const user = userEvent.setup();
    const { onAnswer } = renderCard(
      formQuestion(
        FILE_AND_NOTE,
        NOTE_IS_ONE,
        null,
        reactions({ submitted: true, fieldChanged: ['file'] }),
      ),
    );
    const submit = screen.getByRole('button', { name: 'Answer' });

    await user.click(submit);
    dropFile();
    await endReads();
    expect(waiting.map((one) => one.kind)).toEqual(['submitted']);
    expect(submit).toHaveTextContent('Sending your answer…');
    expect(screen.queryByText('a.txt')).not.toBeInTheDocument();

    await land('submitted');
    expect(onAnswer.mock.calls).toEqual([['int-1', { note: 'one' }]]);
  });

  it('shows no file dropped on an ask-less card during its send', async () => {
    const user = userEvent.setup();
    let accept = (): void => undefined;
    const onSubmitForm = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          accept = resolve;
        }),
    );
    renderAsklessCard(FILE_AND_NOTE, NOTE_IS_ONE, onSubmitForm);

    await user.click(screen.getByRole('button', { name: 'Send' }));
    dropFile();
    await endReads();
    accept();
    await settle();
    expect(screen.getByText('Sent')).toBeInTheDocument();
    expect(screen.queryByText('a.txt')).not.toBeInTheDocument();
    expect(onSubmitForm.mock.calls).toEqual([['tok-1', { note: 'one' }]]);
  });

  it('sends nothing while its file is read, then the file and the text typed meanwhile', async () => {
    const user = userEvent.setup();
    const { onAnswer } = renderCard(formQuestion(FILE_AND_NOTE, null, null));
    const submit = screen.getByRole('button', { name: 'Answer' });

    dropFile();
    await user.click(submit);
    expect(onAnswer).not.toHaveBeenCalled();
    await user.type(screen.getByRole('textbox', { name: 'Note' }), 'typed');

    await endReads();
    expect(screen.getByText('a.txt')).toBeInTheDocument();
    await user.click(submit);
    expect(onAnswer.mock.calls).toEqual([['int-1', { file: 'aGVsbG8=', note: 'typed' }]]);
  });

  it('turns no step while its file is read, and keeps the file and the next step text', async () => {
    const user = userEvent.setup();
    const { onAnswer } = renderCard(
      formQuestion(FILE_AND_NOTE, null, [step('One', 'file'), step('Two', 'note')]),
    );

    dropFile();
    await user.click(screen.getByRole('button', { name: 'Next' }));
    expect(screen.getByText(/Step 1 of 2/)).toBeInTheDocument();

    await endReads();
    await user.click(screen.getByRole('button', { name: 'Next' }));
    await user.type(screen.getByRole('textbox', { name: 'Note' }), 'second');
    await user.click(screen.getByRole('button', { name: 'Submit' }));
    expect(onAnswer.mock.calls).toEqual([['int-1', { file: 'aGVsbG8=', note: 'second' }]]);
  });

  it('keeps the file and the text typed before the page drew the file', async () => {
    const user = userEvent.setup();
    const { onAnswer } = renderCard(formQuestion(FILE_AND_NOTE, null, null));
    const note = screen.getByRole('textbox', { name: 'Note' });

    dropFile();
    await act(async () => {
      for (const end of reads.splice(0)) end();
      for (let turn = 0; turn < 20; turn += 1) await Promise.resolve();
      fireEvent.change(note, { target: { value: 'typed' } });
    });
    await user.click(screen.getByRole('button', { name: 'Answer' }));
    expect(onAnswer.mock.calls).toEqual([['int-1', { file: 'aGVsbG8=', note: 'typed' }]]);
  });

  it("sends a text's reaction the file that was read just before it", async () => {
    const user = userEvent.setup();
    const { onAnswer } = renderCard(
      formQuestion(
        {
          ...FILE_AND_NOTE,
          properties: {
            ...FILE_AND_NOTE.properties,
            count: { type: 'string', title: 'Count' },
          },
        },
        null,
        null,
        reactions({ fieldChanged: ['file', 'note'] }),
      ),
    );
    const note = screen.getByRole('textbox', { name: 'Note' });

    dropFile();
    await act(async () => {
      for (const end of reads.splice(0)) end();
      for (let turn = 0; turn < 20; turn += 1) await Promise.resolve();
      fireEvent.change(note, { target: { value: 'typed' } });
    });
    const sent = vi
      .mocked(fetch)
      .mock.calls.map(
        ([, init]) => JSON.parse(init?.body as string) as { values: Record<string, unknown> },
      );
    expect(sent).toEqual([
      {
        identity: 'site-alpha',
        event: { kind: 'field_changed', field: 'file' },
        values: { file: 'aGVsbG8=' },
      },
      {
        identity: 'site-alpha',
        event: { kind: 'field_changed', field: 'note' },
        values: { file: 'aGVsbG8=', note: 'typed' },
      },
    ]);
    for (const { values } of sent) {
      await land(
        'field_changed',
        okUpdate({ values: { count: Object.hasOwn(values, 'file') ? 'one file' : 'no file' } }),
      );
    }

    expect(screen.getByRole('textbox', { name: 'Count' })).toHaveValue('one file');
    await user.click(screen.getByRole('button', { name: 'Answer' }));
    expect(onAnswer.mock.calls).toEqual([
      ['int-1', { file: 'aGVsbG8=', note: 'typed', count: 'one file' }],
    ]);
  });

  it.each([
    ['Answer', null],
    ['Submit', [step('One', 'note'), step('Two', 'file')]],
    ['Back', [step('One', 'note'), step('Two', 'file')]],
  ] as const)('keeps the focus on "%s" while its file is read', async (name, pages) => {
    const user = userEvent.setup();
    const { onAnswer } = renderCard(formQuestion(FILE_AND_NOTE, null, pages));
    if (pages !== null) await user.click(screen.getByRole('button', { name: 'Next' }));
    const button = screen.getByRole('button', { name });
    button.focus();

    dropFile();
    expect(button).toHaveFocus();
    // jsdom keeps the focus on a natively disabled control, where a browser drops it.
    expect(button).not.toBeDisabled();
    expect(button).toHaveAttribute('aria-disabled', 'true');
    await user.keyboard('{Enter}');
    expect(onAnswer).not.toHaveBeenCalled();
    expect(screen.getByText(/Drag & drop a file here/)).toBeInTheDocument();

    await endReads();
    expect(button).toHaveFocus();
    expect(button).toBeEnabled();
    expect(button).not.toHaveAttribute('aria-disabled');
  });
});

it('posts the fields of a prefilled form in their own order, whichever was edited first', async () => {
  const user = userEvent.setup();
  const { onAnswer } = renderCard(
    formQuestion(
      {
        type: 'object',
        properties: {
          one: { type: 'string', title: 'One' },
          two: { type: 'string', title: 'Two' },
          three: { type: 'string', title: 'Three' },
        },
      },
      { values: { one: '1', two: '2', three: '3' }, options: {} },
      null,
    ),
  );
  await user.type(screen.getByRole('textbox', { name: 'Three' }), 'c');
  await user.type(screen.getByRole('textbox', { name: 'Two' }), 'b');
  await user.click(screen.getByRole('button', { name: 'Answer' }));
  expect(JSON.stringify(onAnswer.mock.calls)).toBe(
    '[["int-1",{"one":"1","two":"2b","three":"3c"}]]',
  );
});
