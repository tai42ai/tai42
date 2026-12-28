import { cleanup, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { formQuestion, renderCard } from '@/question-card.test-support';

afterEach(cleanup);

describe('the direction of a card', () => {
  it("is taken from its own text, a typed field's from what is typed", () => {
    renderCard(
      formQuestion(
        { type: 'object', properties: { note: { type: 'string', title: 'הערה' } } },
        null,
        null,
      ),
    );

    const note = screen.getByRole('textbox', { name: 'הערה' });
    expect(note).toHaveAttribute('dir', 'auto');
    expect(note.closest('.tcw-question')).toHaveAttribute('dir', 'auto');
  });

  it("of a form of several steps is not taken from the widget's own words", () => {
    renderCard(
      formQuestion(
        { type: 'object', properties: { note: { type: 'string', title: 'הערה' } } },
        null,
        [
          {
            title: 'פרטים',
            elements: [{ kind: 'field', name: 'note' }],
            kind: 'input',
            buttonLabel: null,
          },
          { title: 'סיכום', elements: [], kind: 'review', buttonLabel: null },
        ],
      ),
    );

    // `dir="auto"` passes over a `bdi`: the page's title is the first text it reads.
    const words = screen.getByText('Step 1 of 2');
    expect(words).toHaveProperty('tagName', 'BDI');
    expect(words.closest('p')).toHaveTextContent('Step 1 of 2 · פרטים');
  });
});
