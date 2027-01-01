import path from 'node:path';

import lint, { layers } from '@tai42/lint/eslint';

const root = path.resolve(import.meta.dirname, '../..');

/** @param {readonly string[]} source */
const packages = (source) => ({ to: { module: { origin: 'external', source } } });

const testPackages = packages(['vitest', '@testing-library/*']);

export default [
  ...lint(root),
  // The bundles that scripts/build-public.mjs and scripts/build-studio.mjs write.
  { basePath: root, ignores: ['plugins/channel-web/src/tai42_channel_web/{public,studio}'] },
  // The visitor's page and the Studio panel: two bundles, neither importing the other.
  ...layers(
    root,
    [
      { type: 'public', pattern: 'plugins/channel-web/public-src', partialMatch: false },
      { type: 'studio', pattern: 'plugins/channel-web/studio-src', partialMatch: false },
    ],
    [],
    [
      {
        from: { element: { type: 'public' } },
        allow: packages(['react', 'react-dom', '@tai42/studio-sdk']),
      },
      {
        from: { element: { type: 'studio' } },
        allow: packages(['react', '@tai42/studio-sdk', '@tanstack/react-query', 'zod']),
      },
      // What the tests share, in files no test glob names.
      { from: { file: { path: '**/*.test-support.{ts,tsx}' } }, allow: testPackages },
    ],
    [
      {
        from: { element: { type: ['public', 'studio'] } },
        allow: [testPackages, { to: { module: { origin: 'core' } } }],
      },
    ],
  ),
];
