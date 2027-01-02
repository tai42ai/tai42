/**
 * The dark-pages browser smoke. The route-coverage guard
 * (`tests/routing/test_default_router_coverage.py`) already proves every default
 * router answers non-404 at the API level; this is the UI-level companion. The
 * studio stack now serves the REAL default surface (`build_studio_stack` runs
 * `default_routers="all"`), so each Studio nav page is reachable — this walks the
 * grouped nav, opens every feature page FROM the nav, and asserts it RENDERS:
 * its own page heading is present AND no loud failure surface is shown. The Settings
 * page's Sandbox profiles tab, which reads a router of its own, is opened too.
 *
 * "Renders" = the real page heading is visible and NEITHER loud failure surface is
 * present: the app/route error boundary and the reused inline `ErrorState` both
 * render the string "Something went wrong", and the capability boundary's sealed
 * panel renders the "isn't available for your session" copy. Asserting all three
 * absent, plus the page's own `<h1>`, is the browser-level proof that every Studio
 * nav page comes up cleanly under the default-mounted router set. Dashboard
 * (observability) is the page this studio stack did not serve before it moved to
 * `default_routers="all"`; the others were already served here and are covered as
 * full-default-surface regression. A curated manifest that omits a router is what
 * leaves the corresponding page dark — the failure class this guards.
 */
import { expect, type Page, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

import { seedCredential } from './helpers';

test.describe('', { tag: needs('setting:default-routers-all') }, () => {
  /**
   * Every primary-nav page: its nav link's accessible name (the label rendered in
   * the sidebar) paired with the page's own `<h1>` text. The Dashboard row's nav link
   * leads to the observability page, whose `<h1>` is "Dashboard". Ordered as the
   * grouped nav renders: the Dashboard lead row, then Capabilities, Connections,
   * Doors, Activity, Administration.
   *
   * Marketplace lives in Administration but is intentionally NOT walked here: its
   * Browse tab reads a live registry that this smoke stack does not wire (the
   * dedicated marketplace specs gate themselves on `TAI_E2E_MARKETPLACE`), so an
   * unbrowsable registry would surface a loud failure this default-surface smoke
   * must not assert. The Marketplace nav link still renders (its `/api/marketplace`
   * door is mounted under `default_routers="all"`); only its page is left uncovered.
   */
  const NAV_PAGES: readonly { readonly navLabel: string; readonly heading: string }[] = [
    // Dashboard lead row.
    { navLabel: 'Dashboard', heading: 'Dashboard' },
    // Capabilities.
    { navLabel: 'Tools', heading: 'Tools' },
    { navLabel: 'Agents', heading: 'Agents' },
    { navLabel: 'Presets', heading: 'Presets' },
    { navLabel: 'Media formats', heading: 'Media formats' },
    { navLabel: 'Variables', heading: 'Variables' },
    { navLabel: 'My things', heading: 'My things' },
    // Connections. The MCP config editor lives on the Manifest screen (its secret-ref flow is
    // covered by mcp-secret-ref.spec.ts); sub-MCP is the Served endpoints page.
    { navLabel: 'Connectors', heading: 'Connectors' },
    // Doors: the Doors page, then the pages the door registry names.
    { navLabel: 'Doors', heading: 'Doors' },
    { navLabel: 'Conversations', heading: 'Conversations' },
    { navLabel: 'Publishing', heading: 'Publishing' },
    { navLabel: 'Scheduling', heading: 'Scheduling' },
    { navLabel: 'Hooks', heading: 'Hooks' },
    { navLabel: 'Served endpoints', heading: 'Served endpoints' },
    // Activity.
    { navLabel: 'Interactions', heading: 'Interactions' },
    { navLabel: 'Notifications', heading: 'Notifications' },
    { navLabel: 'States', heading: 'States' },
    // Administration.
    { navLabel: 'Members', heading: 'Members' },
    { navLabel: 'Settings', heading: 'Settings' },
    { navLabel: 'Storage', heading: 'Storage' },
    { navLabel: 'Manifest', heading: 'Manifest' },
    { navLabel: 'System', heading: 'System' },
  ];

  /** The grouped nav's five section headers, in render order under the Dashboard row. */
  const NAV_SECTIONS = [
    'Capabilities',
    'Connections',
    'Doors',
    'Activity',
    'Administration',
  ] as const;

  /**
   * Assert the routed feature page came up cleanly: its own heading is visible and
   * neither loud failure surface (the error boundary / inline ErrorState "Something
   * went wrong", or the capability boundary's sealed panel) is on the page.
   */
  async function assertPageRenders(page: Page, heading: string): Promise<void> {
    await expect(page.getByRole('heading', { name: heading, level: 1 })).toBeVisible();
    await expect(page.getByText('Something went wrong')).toHaveCount(0);
    await expect(page.getByText("isn't available for your session")).toHaveCount(0);
  }

  test('the grouped primary nav renders its Dashboard lead row and five sections', async ({
    page,
  }) => {
    await seedCredential(page);
    await page.goto('/tools');

    const nav = page.getByRole('navigation', { name: 'Primary' });
    await expect(nav).toBeVisible();

    // The standalone Dashboard lead row is a link above the labelled sections.
    await expect(nav.getByRole('link', { name: 'Dashboard', exact: true })).toBeVisible();

    // Each section's list of links is named by its visible header. The header is reached
    // through the list it names, since a section and a link in it may share a name.
    for (const section of NAV_SECTIONS) {
      const list = nav.getByRole('list', { name: section, exact: true });
      await expect(list).toBeVisible();
      const headerId = await list.getAttribute('aria-labelledby');
      const header = nav.locator(`[id="${String(headerId)}"]`);
      await expect(header).toBeVisible();
      await expect(header).toHaveText(section);
    }

    // Every feature nav link is present under the primary nav.
    for (const { navLabel } of NAV_PAGES) {
      await expect(nav.getByRole('link', { name: navLabel, exact: true })).toBeVisible();
    }
  });

  for (const { navLabel, heading } of NAV_PAGES) {
    test(`the ${navLabel} page opens from the nav and renders`, async ({ page }) => {
      await seedCredential(page);
      await page.goto('/tools');

      // Reach the page through the primary nav (proves the grouped-nav wiring), then
      // assert the routed page rendered cleanly.
      await page
        .getByRole('navigation', { name: 'Primary' })
        .getByRole('link', { name: navLabel, exact: true })
        .click();
      await assertPageRenders(page, heading);
    });
  }

  test('the Settings page opens its Sandbox profiles tab and renders', async ({ page }) => {
    await seedCredential(page);
    await page.goto('/settings');
    await page.getByRole('tab', { name: 'Sandbox profiles', exact: true }).click();
    await expect(page.getByRole('rowheader', { name: 'default', exact: true })).toBeVisible();
    await assertPageRenders(page, 'Settings');
  });
});
