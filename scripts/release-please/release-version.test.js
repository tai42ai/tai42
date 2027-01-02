import assert from 'node:assert/strict';
import { test } from 'node:test';

import { Version } from 'release-please/build/src/version.js';

import { releaseVersion } from './release-version.js';

test('the version a release carries is returned', () => {
  const version = Version.parse('1.2.3');
  assert.equal(releaseVersion({ version }, 'pkg'), version);
});

test('a release with no version is refused', () => {
  assert.throws(() => releaseVersion({}, 'pkg'), /the release of pkg no version/);
});
