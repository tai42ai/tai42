/**
 * Build this plugin's Studio bundle (the entry-gate route panel) and emit its
 * `studio-manifest.json`. Run as `pnpm run build:studio` (part of `pnpm run build`); CI runs
 * it before the freshness gate.
 *
 * Unlike the self-contained public page, this bundle runs INSIDE the Studio host: `react`,
 * `react-dom`, their subpath entries and `@tai42/studio-sdk` are EXTERNAL — exactly the
 * modules the host serves through its import map — so the panel binds the host's React and
 * design-system singletons. Everything else (`@tanstack/react-query`, `zod`) is bundled in.
 *
 * The panel styles itself with SDK components and `var(--tai-*)` tokens only, so the build
 * emits NO stylesheet; an emitted `.css` asset fails the build, since an unscoped stylesheet
 * injected into the host would leak into the shell.
 *
 * The manifest carries the plugin name (the Python package name), the plugin version (read
 * from pyproject so it can never drift from the Python package), the targeted
 * `STUDIO_PLUGIN_API_VERSION` (read from the installed SDK source), the contributions — the
 * one route panel `index.tsx` registers — the entry filename, and a sha384 integrity entry for
 * every emitted file. The skeleton re-hashes each served file at startup and rejects a
 * mismatch, so the hashes must be real.
 */
import { existsSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import react from '@vitejs/plugin-react';
import { build, esmExternalRequirePlugin } from 'vite';

import { integrityOf, PACKAGE_NAME, readPluginVersion } from './bundle-manifest.mjs';

const scriptDir = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(scriptDir, '..');
const srcDir = resolve(repoRoot, 'studio-src');
const entryFile = resolve(srcDir, 'index.tsx');
const outDir = resolve(repoRoot, 'src', 'tai42_channel_web', 'studio');
const sdkVersionFile = resolve(
  repoRoot,
  'node_modules',
  '@tai42',
  'studio-sdk',
  'src',
  'plugin',
  'version.ts',
);

const MANIFEST_FILENAME = 'studio-manifest.json';

/** The shared modules the host provides through the import map. */
const EXTERNAL = [
  'react',
  'react-dom',
  'react/jsx-runtime',
  'react-dom/client',
  '@tai42/studio-sdk',
];

/** Read STUDIO_PLUGIN_API_VERSION from the installed SDK source, the single source of truth. */
function readApiVersion() {
  if (!existsSync(sdkVersionFile)) {
    throw new Error(
      `@tai42/studio-sdk is not installed: ${sdkVersionFile} is missing. Run ` +
        '`pnpm install --frozen-lockfile`.',
    );
  }
  const source = readFileSync(sdkVersionFile, 'utf8');
  const version = /export const STUDIO_PLUGIN_API_VERSION\s*=\s*(\d+)\s*;/.exec(source)?.[1];
  if (version === undefined) {
    throw new Error(`could not read STUDIO_PLUGIN_API_VERSION from ${sdkVersionFile}`);
  }
  return Number.parseInt(version, 10);
}

async function main() {
  // Pin NODE_ENV so the committed dist does not depend on the build environment.
  process.env.NODE_ENV = 'production';
  await build({
    root: srcDir,
    configFile: false,
    logLevel: 'warn',
    publicDir: false,
    plugins: [react()],
    define: { 'process.env.NODE_ENV': JSON.stringify('production') },
    build: {
      outDir,
      emptyOutDir: true,
      target: 'es2022',
      minify: true,
      modulePreload: { polyfill: false },
      lib: { entry: entryFile, formats: ['es'] },
      rollupOptions: {
        // The host's shared runtimes stay external; a bundled CommonJS dependency's
        // `require()` of one is rewritten to an ESM import (the browser has no `require`).
        plugins: [esmExternalRequirePlugin({ external: EXTERNAL })],
        output: {
          // `build.minify` keeps a library's line breaks for a bundler to read after it; none reads this one.
          minify: true,
          entryFileNames: 'tai42-channel-web-[hash].js',
          chunkFileNames: 'tai42-channel-web-chunk-[hash].js',
          assetFileNames: 'tai42-channel-web-[hash][extname]',
        },
      },
    },
  });

  const emitted = readdirSync(outDir);
  const stylesheets = emitted.filter((name) => name.endsWith('.css'));
  if (stylesheets.length > 0) {
    throw new Error(`the studio bundle must emit no stylesheet, got: ${stylesheets.join(', ')}`);
  }
  const entries = emitted.filter((name) => name.endsWith('.js') && !name.includes('-chunk-'));
  const [entry] = entries;
  if (entry === undefined || entries.length !== 1) {
    throw new Error(
      `expected exactly one emitted JS entry, got ${entries.length}: ${emitted.join(', ')}`,
    );
  }

  const integrity = integrityOf(outDir, MANIFEST_FILENAME);

  const manifest = {
    name: PACKAGE_NAME,
    version: readPluginVersion(),
    api_version: readApiVersion(),
    entry,
    integrity,
    contributions: {
      tool_panels: {},
      pages: [],
      settings_tabs: [],
      nav_entries: [],
      // index.tsx registers exactly the `web` channel's route panel; the host refuses a
      // bundle whose registered route panels differ from this list.
      route_panels: ['web'],
    },
  };

  writeFileSync(
    resolve(outDir, MANIFEST_FILENAME),
    JSON.stringify(manifest, null, 2) + '\n',
    'utf8',
  );
  console.log(
    `${PACKAGE_NAME} studio bundle built: ${outDir}\n  entry: ${entry}\n  api_version: ${String(manifest.api_version)}\n  files: ${Object.keys(integrity).join(', ')}`,
  );
}

await main();
