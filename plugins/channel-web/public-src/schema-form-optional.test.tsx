import { cleanup, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it } from 'vitest';

import { formQuestion, renderCard } from '@/question-card.test-support';
import type { JsonSchema } from '@/transcript-model';

afterEach(cleanup);

const form = (properties: Record<string, JsonSchema>): JsonSchema => ({
  type: 'object',
  properties,
});
const tags: JsonSchema = {
  type: 'array',
  title: 'Tags',
  items: { type: 'string', enum: ['a', 'b'] },
};

describe('an optional field left empty', () => {
  it('is left out of the answer', async () => {
    const user = userEvent.setup();
    const { onAnswer } = renderCard(
      formQuestion(
        form({
          name: { type: 'string', title: 'Name' },
          note: { type: 'string', title: 'Note' },
          tags,
          lines: { type: 'array', title: 'Lines', items: { type: 'string' } },
        }),
        { values: { note: '' }, options: {} },
        null,
      ),
    );

    await user.type(screen.getByRole('textbox', { name: 'Name' }), 'x');
    await user.clear(screen.getByRole('textbox', { name: 'Name' }));
    await user.click(screen.getByRole('checkbox', { name: 'a' }));
    await user.click(screen.getByRole('checkbox', { name: 'a' }));
    await user.click(screen.getByRole('button', { name: 'Add item' }));
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    expect(onAnswer).toHaveBeenCalledExactlyOnceWith('int-1', {});
  });

  it('does not hold the form, whatever its schema asks of a filled one', async () => {
    const user = userEvent.setup();
    const { onAnswer } = renderCard(
      formQuestion(form({ tags: { ...tags, minItems: 2 } }), null, null),
    );

    await user.click(screen.getByRole('checkbox', { name: 'a' }));
    await user.click(screen.getByRole('checkbox', { name: 'a' }));
    await user.click(screen.getByRole('button', { name: 'Answer' }));

    expect(onAnswer).toHaveBeenCalledExactlyOnceWith('int-1', {});
  });
});
