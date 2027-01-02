import { cleanup, screen, waitFor } from '@testing-library/react';
import userEvent, { type UserEvent } from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { mountRoot, okUpdate, reactions, stubFetch } from '@/form-reaction.test-support';
import { formQuestion, renderCard } from '@/question-card.test-support';
import type { FormPage, FormReactions, JsonSchema } from '@/transcript-model';

afterEach(() => {
  cleanup();
  document.getElementById('root')?.remove();
  vi.unstubAllGlobals();
});

beforeEach(mountRoot);

const how: JsonSchema = { type: 'string', enum: ['call', 'mail', 'visit'] };
const number: JsonSchema = { type: 'string', title: 'Number' };
const shape = (
  title: string,
  properties: Record<string, JsonSchema>,
  required: string[],
): JsonSchema => ({
  type: 'object',
  title,
  properties,
  required,
});
const shownFor = (way: string, field: JsonSchema): JsonSchema => ({
  ...field,
  visibleWhen: { field: 'how', equals: way },
});
const CALL = shape('Call', { how, number }, ['number']);
const QUIET_CALL = shape('Call', { how, number: shownFor('call', number) }, ['number']);
const ADDRESS = shownFor('mail', { type: 'string', title: 'Address' });
const MAIL = shape('Mail', { how, address: ADDRESS }, ['address']);

function page(title: string, name: string): FormPage {
  return { title, elements: [{ kind: 'field', name }], kind: 'input', buttonLabel: null };
}

/** Draw the form of a `contact` that takes one of `shapes`, opened on the value `contact`. */
function openForm(
  shapes: JsonSchema[],
  contact: unknown,
  pages: readonly FormPage[] | null = null,
  reacting: FormReactions | null = null,
): ReturnType<typeof renderCard> {
  const note: JsonSchema = { type: 'string', title: 'Note' };
  const properties = { contact: { anyOf: shapes }, note };
  const schema: JsonSchema = { type: 'object', properties, required: ['contact'] };
  return renderCard(formQuestion(schema, { values: { contact }, options: {} }, pages, reacting));
}

async function choose(user: UserEvent, way: string): Promise<void> {
  await user.click(screen.getByRole('radio', { name: way }));
}

async function press(user: UserEvent, name: string): Promise<void> {
  await user.click(screen.getByRole('button', { name }));
}

// Each opens on an answer that lacks nothing the mail shape shows for it.
describe.each<[string, JsonSchema, string]>([
  ['one that always shows its field', CALL, 'visit'],
  ['one that hides its field too', QUIET_CALL, 'call'],
])('a shape that hides its required field, beside %s', (_kind, beside, opened) => {
  describe.each<[string, JsonSchema[]]>([
    ['last', [beside, MAIL]],
    ['first', [MAIL, beside]],
  ])('listed %s', (_order, shapes) => {
    it('sends the answer the form opened on, asking for no hidden field', async () => {
      const user = userEvent.setup();
      const { onAnswer } = openForm(shapes, { how: opened });

      expect(screen.queryByLabelText(/Number|Address/)).not.toBeInTheDocument();
      await press(user, 'Answer');

      await waitFor(() => {
        expect(onAnswer).toHaveBeenCalledExactlyOnceWith('int-1', { contact: { how: opened } });
      });
    });

    it('asks for the field once a changed choice shows it', async () => {
      const user = userEvent.setup();
      const { onAnswer } = openForm(shapes, { how: opened });

      await choose(user, 'mail');
      const address = screen.getByLabelText(/Address/);
      await press(user, 'Answer');

      expect(await screen.findByText('This field is required')).toBeInTheDocument();
      expect(onAnswer).not.toHaveBeenCalled();

      await user.type(address, 'a@b.c');
      await press(user, 'Answer');
      const contact = { how: 'mail', address: 'a@b.c' };
      await waitFor(() => {
        expect(onAnswer).toHaveBeenCalledExactlyOnceWith('int-1', { contact });
      });
    });

    it('holds the step whose shown field is empty', async () => {
      const user = userEvent.setup();
      openForm(shapes, { how: opened }, [page('One', 'contact'), page('Two', 'note')]);

      await choose(user, 'mail');
      await press(user, 'Next');

      expect(await screen.findByText('This field is required')).toBeInTheDocument();
      expect(screen.getByLabelText(/Address/)).toBeInTheDocument();
    });

    it('asks for the field after a reaction that leaves the value as it is', async () => {
      const user = userEvent.setup();
      const fetched = stubFetch(okUpdate({ values: { note: 'x' } }));
      const { onAnswer } = openForm(
        shapes,
        { how: opened },
        null,
        reactions({ fieldChanged: ['contact'] }),
      );

      await choose(user, 'mail');
      await waitFor(() => {
        expect(fetched).toHaveBeenCalledOnce();
      });
      await press(user, 'Answer');

      expect(await screen.findByText('This field is required')).toBeInTheDocument();
      expect(onAnswer).not.toHaveBeenCalled();
    });

    describe('where a reaction gives a value of the other shape', () => {
      const contact = { how: 'mail', address: 'a@b.c' };

      it('sends what the reaction to the submit gave', async () => {
        const user = userEvent.setup();
        stubFetch(okUpdate({ values: { contact } }));
        const { onAnswer } = openForm(
          shapes,
          { how: 'call', number: '1' },
          null,
          reactions({ submitted: true }),
        );

        await press(user, 'Answer');

        await waitFor(() => {
          expect(onAnswer).toHaveBeenCalledExactlyOnceWith('int-1', { contact });
        });
      });

      it('sends what a later step gave', async () => {
        const user = userEvent.setup();
        const fetched = stubFetch(okUpdate({ values: { contact } }));
        const { onAnswer } = openForm(
          shapes,
          { how: 'call', number: '1' },
          [page('One', 'contact'), page('Two', 'note')],
          reactions({ fieldChanged: ['note'] }),
        );

        await press(user, 'Next');
        await user.type(await screen.findByRole('textbox', { name: 'Note' }), 'x');
        await waitFor(() => {
          expect(fetched).toHaveBeenCalledOnce();
        });
        await press(user, 'Submit');

        await waitFor(() => {
          expect(onAnswer).toHaveBeenCalledExactlyOnceWith('int-1', { contact, note: 'x' });
        });
      });
    });
  });
});
