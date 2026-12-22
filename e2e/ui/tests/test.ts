import { test as base } from '@playwright/test';

import { repeatableReads } from './helpers';

/** Every spec's `test`: its `request` sends reads through the stale-connection resend seam. */
export const test = base.extend({
  request: async ({ request }, use) => {
    await use(repeatableReads(request));
  },
});
