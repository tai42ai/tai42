import { describe, expect, it } from 'vitest';

import { applyFrame } from '@/frame-reducer';
import { fold, frame, questionFrame, reactionFrame, TS } from '@/frame-reducer.test-support';
import { EMPTY_MODEL } from '@/transcript-model';

const message = frame('chat.message', { id: 'm1', direction: 'out', text: 'hi', ts: TS });
const put = reactionFrame('r1');
const takenOff = reactionFrame('r2', { removed: true });

describe('applyFrame: chat.message_reaction', () => {
  it('puts each emoji once, in order, and adds no item', () => {
    const model = fold(
      EMPTY_MODEL,
      message,
      put,
      reactionFrame('r2', { emoji: '🙏' }),
      reactionFrame('r3'),
    );

    expect(model.reactions.get('m1')).toEqual({ in: ['👍', '🙏'], out: [] });
    expect(model.items).toHaveLength(1);
  });

  it('takes off the one emoji the frame names', () => {
    const model = fold(
      EMPTY_MODEL,
      put,
      reactionFrame('r2', { emoji: '🙏' }),
      reactionFrame('r3', { removed: true }),
    );

    expect(model.reactions.get('m1')?.in).toEqual(['🙏']);
  });

  it('keeps the two sides and the messages apart', () => {
    const model = fold(
      EMPTY_MODEL,
      put,
      reactionFrame('r2', { direction: 'out' }),
      reactionFrame('r3', { message_id: 'm2' }),
      reactionFrame('r4', { removed: true }),
    );

    expect(model.reactions.get('m1')).toEqual({ in: [], out: ['👍'] });
    expect(model.reactions.get('m2')).toEqual({ in: ['👍'], out: [] });
  });

  it('changes nothing at any step of a replay', () => {
    const model = fold(EMPTY_MODEL, message, put, takenOff);

    for (const replayed of [message, put, takenOff]) {
      expect(fold(model, replayed).reactions.get('m1')?.in).toEqual([]);
    }
  });

  it('holds the emoji of a message that comes later, through every other fold', () => {
    const model = fold(
      EMPTY_MODEL,
      put,
      message,
      message,
      questionFrame('confirm'),
      frame('chat.answered', { id: 'a1', interaction_id: 'int-1' }),
    );

    expect(model.reactions.get('m1')?.in).toEqual(['👍']);
    expect(model.settled.get('int-1')).toBe('answered');
  });

  it('leaves the previous model untouched', () => {
    const first = fold(EMPTY_MODEL, put);
    fold(first, takenOff);

    expect(first.reactions.get('m1')?.in).toEqual(['👍']);
    expect(EMPTY_MODEL.reactions.size).toBe(0);
  });

  it.each([
    ['a missing id', reactionFrame('r1', { id: undefined })],
    ['an unparsable timestamp', reactionFrame('r1', { ts: 'soon' })],
    ['a missing message id', reactionFrame('r1', { message_id: undefined })],
    ['no emoji', reactionFrame('r1', { emoji: null })],
  ])('surfaces %s as malformed rather than dropping it', (_label, bad) => {
    expect(applyFrame(EMPTY_MODEL, bad).kind).toBe('malformed');
  });
});
