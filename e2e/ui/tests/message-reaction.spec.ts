/**
 * An emoji on a message, walked from both of its sides over the real stack: a visitor writes
 * on the web chat page of a route, Studio's Conversations puts an emoji on that message, and
 * the visitor's page shows it there; the visitor then taps an emoji under the answer, sees it
 * there and takes it off.
 */
import { expect, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import { FETCH_STREAMS_TAG } from './engine-tags';
import { apiHeaders, mintKey, revokeKey, seedCredential, uniq } from './helpers';

const declared = needs('kind:channels:web', 'kind:identity', 'probe-tools', 'mutable');

test.describe('', { tag: [...declared, FETCH_STREAMS_TAG] }, () => {
  const EMOJI = '👍';

  test("Studio's emoji shows on the visitor's message, and the visitor puts one on the answer and takes it off", async ({
    page,
    browser,
    request,
  }) => {
    const runsAs = uniq('react-key');
    await mintKey(request, { userId: runsAs });
    const identity = uniq('react-site').replace(/_/g, '-');
    const route = uniq('react-route').replace(/_/g, '-');
    const made = await request.post(`/api/conversations/${route}`, {
      headers: apiHeaders(),
      data: {
        door: 'channel:web',
        target_kind: 'tool',
        target_name: 'e2e_echo',
        runs_as: runsAs,
        our_identity: identity,
        // The visitor's tap starts a turn with no message, which runs nothing and answers nothing.
        start_expr: {
          content: 'if .message == null then null else {payload: ("Answer to " + .message)} end',
        },
      },
    });
    expect(made.status(), await made.text()).toBe(200);
    try {
      const text = uniq('hello');
      await page.goto(`/api/channels/web/chat/${identity}`);
      await page.getByRole('textbox', { name: 'Message', exact: true }).fill(text);
      await page.getByRole('button', { name: 'Send message', exact: true }).click();

      const entry = (words: string) =>
        page.locator('.tcw-group').filter({ has: page.getByText(words, { exact: true }) });
      const message = entry(text);
      const answer = entry(`Answer to ${text}`);
      await expect(answer).toBeVisible({ timeout: 30_000 });

      const studioContext = await browser.newContext();
      const studio = await studioContext.newPage();
      await seedCredential(studio);
      await studio.goto('/conversations');
      await studio.getByRole('link', { name: `Open route ${route}`, exact: true }).click();
      await studio
        .getByTestId('conversation-thread-list')
        .getByRole('link', { name: /^Open thread / })
        .click();
      await studio
        .getByTestId('conversation-exchange')
        .filter({ hasText: text })
        .getByRole('button', { name: /^React to message / })
        .click();
      const popover = studio.getByRole('dialog', { name: /^React to message / });
      await popover.getByRole('textbox', { name: 'Emoji', exact: true }).fill(EMOJI);
      await popover.getByRole('button', { name: 'Send', exact: true }).click();
      await expect(popover).toBeHidden();
      await studioContext.close();

      await expect(
        message.getByRole('img', { name: `Reaction ${EMOJI}`, exact: true }),
      ).toBeVisible();

      await answer.getByRole('button', { name: 'React', exact: true }).click();
      await answer
        .getByRole('group', { name: 'React to this message', exact: true })
        .getByRole('button', { name: EMOJI, exact: true })
        .click();
      const own = answer.getByRole('button', {
        name: `Remove your reaction ${EMOJI}`,
        exact: true,
      });
      await expect(own).toBeVisible();
      await own.click();
      await expect(own).toBeHidden();
      await expect(answer.getByRole('button', { name: 'React', exact: true })).toBeVisible();
    } finally {
      const deleted = await request.delete(`/api/conversations/${route}`, {
        headers: apiHeaders(),
      });
      expect(deleted.status(), await deleted.text()).toBe(200);
      await revokeKey(request, runsAs);
    }
  });
});
