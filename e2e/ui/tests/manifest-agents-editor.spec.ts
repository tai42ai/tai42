/**
 * The Manifest page's agents-entries editor follows the caller's projection. Both
 * agents-entries doors (`POST /api/agents-config/entries`, `DELETE …/{title}`) are
 * `fenced`, so an administrator's projection lists them and the editor renders, while an
 * editor's projection omits them and the "Agents" section is withdrawn. The editor still
 * reaches the grantable tools-entries doors, so its "Tools" section renders in the same
 * card: the agents section's absence is the fence, not a page the member cannot open.
 */
import { expect, type Page, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import { createMemberSession, provisionAdminSession, seedCredential } from './helpers';

test.describe('', { tag: needs('kind:identity', 'kind:accounts', 'mutable') }, () => {
  /** Open the Manifest page once the caller's capability projection has answered. */
  async function openManifestPage(page: Page): Promise<void> {
    const projection = page.waitForResponse(
      (res) => new URL(res.url()).pathname === '/api/auth/me' && res.request().method() === 'GET',
    );
    await page.goto('/manifest');
    expect((await projection).status()).toBe(200);
    await expect(
      page.getByRole('heading', { level: 1, name: 'Manifest', exact: true }),
    ).toBeVisible();
  }

  test('an administrator is shown the agents-entries editor', async ({ page, request }) => {
    await seedCredential(page, await provisionAdminSession(request));
    await openManifestPage(page);

    await expect(
      page.getByRole('heading', { level: 2, name: 'Manifest sections', exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole('heading', { level: 3, name: 'Agents', exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole('button', { name: 'Add agent entries', exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole('button', { name: 'Remove agent entry', exact: true }),
    ).toBeVisible();
  });

  test('a member is not shown the agents-entries editor', async ({ page, request }) => {
    await seedCredential(page, await createMemberSession(request, 'editor'));
    await openManifestPage(page);

    // The tools section renders off the same projection read as the agents section, so
    // once it is up the agents section's absence is settled, not pending.
    await expect(
      page.getByRole('heading', { level: 2, name: 'Manifest sections', exact: true }),
    ).toBeVisible();
    await expect(page.getByRole('heading', { level: 3, name: 'Tools', exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Add tool entries', exact: true })).toBeVisible();

    await expect(page.getByRole('heading', { level: 3, name: 'Agents', exact: true })).toHaveCount(
      0,
    );
    await expect(page.getByRole('button', { name: 'Add agent entries', exact: true })).toHaveCount(
      0,
    );
    await expect(page.getByRole('button', { name: 'Remove agent entry', exact: true })).toHaveCount(
      0,
    );
  });
});
