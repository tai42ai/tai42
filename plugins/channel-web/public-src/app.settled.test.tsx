import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { app } from '@/app.test-support';
import { BACKLOG_DONE, frame, pushable, TS } from '@/stream-driver.test-support';

const api = vi.hoisted(() => ({ openChatStream: vi.fn() }));

vi.mock('@/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api')>()),
  ...api,
}));

afterEach(() => {
  cleanup();
  api.openChatStream.mockReset();
});

const QUESTION = frame('chat.question', {
  id: 'q1',
  interaction_id: 'int-1',
  question: 'Deploy?',
  answer_format: 'confirm',
  options: null,
  timeout_at: new Date(Date.now() + 600_000).toISOString(),
  ts: TS,
});

describe('a question that ended elsewhere', () => {
  it.each([
    ['answered', 'Answered'],
    ['withdrawn', 'Closed'],
  ] as const)('settles its card %s from the stream, its controls gone', async (end, badge) => {
    const stream = pushable();
    api.openChatStream.mockResolvedValue(stream.response);
    render(app());

    stream.push(QUESTION);
    stream.push(BACKLOG_DONE);
    expect(await screen.findByRole('button', { name: 'Yes' })).toBeInTheDocument();

    stream.push(frame('chat.settled', { id: 's1', interaction_id: 'int-1', end, ts: TS }));

    expect(await screen.findByText(badge)).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Yes' })).not.toBeInTheDocument(),
    );
  });
});
