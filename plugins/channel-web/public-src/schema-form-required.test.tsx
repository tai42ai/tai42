import { cleanup, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, assert, describe, expect, it } from 'vitest';

import { mountPageRoot } from '@/page-root.test-support';
import { formQuestion, renderCard } from '@/question-card.test-support';
import type { JsonSchema } from '@/transcript-model';

afterEach(cleanup);

const SCHEMA: JsonSchema = {
  type: 'object',
  properties: {
    name: { type: 'string', title: 'Name' },
    tags: {
      type: 'array',
      title: 'Tags',
      items: { type: 'string', enum: ['a', 'b'] },
      minItems: 2,
    },
    lines: { type: 'array', title: 'Lines', items: { type: 'string' } },
  },
};

describe('a required field left empty', () => {
  it('reads as required for a text emptied again and a list with nothing picked', async () => {
    const user = userEvent.setup();
    const { onAnswer } = renderCard(
      formQuestion({ ...SCHEMA, required: ['name', 'tags'] }, null, null),
    );

    await user.type(screen.getByRole('textbox', { name: 'Name' }), 'x');
    await user.clear(screen.getByRole('textbox', { name: 'Name' }));
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    expect(await screen.findAllByText('This field is required')).toHaveLength(2);
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it("reads the route's own text, in its language", async () => {
    mountPageRoot({}, { field_required: 'Bitte ausfüllen.' }, 'de');
    const user = userEvent.setup();
    renderCard(formQuestion({ ...SCHEMA, required: ['name'] }, null, null));

    await user.click(screen.getByRole('button', { name: 'Answer' }));

    expect(await screen.findByText('Bitte ausfüllen.')).toBeInTheDocument();
  });

  it('reads as required for a list of blank lines', async () => {
    const user = userEvent.setup();
    const { onAnswer } = renderCard(formQuestion({ ...SCHEMA, required: ['lines'] }, null, null));

    await user.click(screen.getByRole('button', { name: 'Add item' }));
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    expect(await screen.findByText('This field is required')).toBeInTheDocument();
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it('posts a list as entered, a blank line beside a filled one with it', async () => {
    const user = userEvent.setup();
    const { onAnswer } = renderCard(formQuestion({ ...SCHEMA, required: ['lines'] }, null, null));

    await user.click(screen.getByRole('button', { name: 'Add item' }));
    await user.click(screen.getByRole('button', { name: 'Add item' }));
    const [, second] = screen.getAllByRole('textbox').slice(-2);
    assert.exists(second);
    await user.type(second, 'x');
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    expect(onAnswer).toHaveBeenCalledExactlyOnceWith('int-1', { lines: ['', 'x'] });
  });
});
