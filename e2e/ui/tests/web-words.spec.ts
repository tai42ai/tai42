/**
 * A web route's own reply texts in the REAL widget bundle: the chat page carries the route's
 * texts as `data-words`, and a refused answer reads the route's `answer_rejected` with the
 * answer door's own reason filled into `{reason}`.
 *
 * The refusal comes from the answer door itself: the form's `multipleOf` shape is checked by
 * the door, not by the widget, so the widget sends `3` and the door refuses it with a reason.
 */
import { expect, test, type APIResponse } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import { apiHeaders, mintKey, resolveWebVisitorId, revokeKey, uniq, webSessionCookie } from './helpers';
import { usesFetchStreams } from './engine-tags';

const NEEDS = needs('kind:channels:web', 'kind:interactions', 'mutable', 'probe-tools', 'store:redis');

test.describe('', { tag: NEEDS }, () => {
  const SCHEMA = {
    type: 'object',
    required: ['even'] as string[],
    properties: { even: { type: 'integer', title: 'Even', multipleOf: 2 } },
  };

  test("a refused answer reads the route's own text with the door's reason", usesFetchStreams, async ({
    page,
    request,
  }) => {
    const identity = uniq('wordsite').replace(/_/g, '-');
    const execId = uniq('words-exec');
    await mintKey(request, { userId: execId });
    const route = `/api/conversations/${uniq('words-route').replace(/_/g, '-')}`;
    const made = await request.post(route, {
      headers: apiHeaders(),
      data: {
        door: 'channel:web',
        target_kind: 'tool',
        target_name: 'e2e_record',
        runs_as: execId,
        our_identity: identity,
        start_expr: { content: '{key: .message, value: .message}' },
        reply_expr: { content: 'null' },
        reply_texts: { answer_rejected: { en: 'Not this time: {reason}' } },
        locale: 'en',
      },
    });
    expect(made.status(), await made.text()).toBe(200);
    try {
      await page.goto(`/api/channels/web/chat/${identity}`);
      const token = (await page.context().cookies()).find((c) => c.name === webSessionCookie(identity))?.value;
      expect(token, 'the chat page minted no web-session cookie').toBeTruthy();
      const visitorId = await resolveWebVisitorId(token as string);

      const question = uniq('words_q');
      const askPromise: Promise<APIResponse> = request.post('/api/run-tool', {
        headers: apiHeaders(),
        timeout: 90_000,
        data: {
          tool_name: 'ask',
          arguments: {
            question,
            channel: 'web',
            recipient: `${identity}:${visitorId}`,
            answer_format: 'form',
            schema: SCHEMA,
            timeout: 120,
          },
        },
      });

      const card = page.locator('.tcw-question-form');
      const answer = card.getByRole('button', { name: 'Answer', exact: true });
      await card.getByLabel('Even', { exact: true }).fill('3');
      const refused = page.waitForResponse(
        (res) => res.request().method() === 'POST' && /\/questions\/[^/]+\/answer$/.test(res.url()),
      );
      await answer.click();
      const refusal = await refused;
      expect(refusal.status()).toBe(400);
      const body = (await refusal.json()) as { error: string; code: string; reason: string };
      expect(body.code).toBe('answer_refused');
      expect(body.reason).toBeTruthy();
      await expect(page.locator('.tcw-question-error')).toHaveText(`Not this time: ${body.reason}`);

      // The question stays answerable: a value in the shape resolves the parked ask.
      await card.getByLabel('Even', { exact: true }).fill('4');
      await answer.click();
      const askRes = await askPromise;
      expect(askRes.status(), await askRes.text()).toBe(200);
      expect(((await askRes.json()) as { data: unknown }).data).toEqual({
        kind: 'result',
        result: { answer: { even: 4 }, reply_to: null, params: null },
      });
    } finally {
      const deleted = await request.delete(route, { headers: apiHeaders() });
      expect(deleted.status(), await deleted.text()).toBe(200);
      await revokeKey(request, execId);
    }
  });
});
