/**
 * Build this plugin's Studio bundle, the `web` channel's route panel, and its
 * `studio-manifest.json`. Run as `pnpm run build:studio` (part of `pnpm run build`); CI runs
 * it before the freshness gate.
 *
 * Unlike the self-contained public page, this bundle runs INSIDE the Studio host, on the
 * host's own React and SDK. The panel styles itself with SDK components and `var(--tai-*)`
 * tokens only, so a stylesheet fails the build: injected into the host, it would leak into
 * the shell.
 */
import { resolve } from 'node:path';

import { buildStudioPlugin } from '@tai42/studio-sdk/plugin-build';

import { PACKAGE_NAME } from './bundle-manifest.mjs';

await buildStudioPlugin({
  root: resolve(import.meta.dirname, '..'),
  package: PACKAGE_NAME,
  // index.tsx registers exactly the `web` channel's route panel; the host refuses a bundle
  // whose registered route panels differ from this list.
  contributions: { route_panels: ['web'] },
  check: ({ assets }) => {
    const stylesheets = assets.filter((name) => name.endsWith('.css'));
    if (stylesheets.length > 0) {
      throw new Error(`the studio bundle must emit no stylesheet, got: ${stylesheets.join(', ')}`);
    }
  },
});
