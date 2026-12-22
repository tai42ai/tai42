// Tests for the JSON files release-please-config.json has release-please write.
// release-please parses such a file and prints it whole, so a number a
// JavaScript double cannot hold, or a layout JSON.stringify does not print,
// comes back changed. Each file goes through the pinned release-please's own
// updater and must differ in the line of its version alone.

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {GenericJson} = require('release-please/build/src/updaters/generic-json');
const {Version} = require('release-please/build/src/version');

const WORKSPACE_ROOT = path.resolve(__dirname, '..', '..');
const NEXT_VERSION = '999.0.0';

const {packages} = JSON.parse(fs.readFileSync(path.join(WORKSPACE_ROOT, 'release-please-config.json'), 'utf8'));
const jsonFiles = Object.entries(packages).flatMap(([directory, entry]) =>
  (entry['extra-files'] ?? [])
    .filter(file => file.type === 'json')
    .map(file => ({file: path.posix.join(directory, file.path), jsonpath: file.jsonpath})),
);

for (const {file, jsonpath} of jsonFiles) {
  test(`release-please changes only the version line of ${file}`, () => {
    const before = fs.readFileSync(path.join(WORKSPACE_ROOT, file), 'utf8');
    const after = new GenericJson(jsonpath, Version.parse(NEXT_VERSION)).updateContent(before);
    const [linesBefore, linesAfter] = [before.split('\n'), after.split('\n')];
    assert.equal(linesAfter.length, linesBefore.length);
    const changed = linesAfter.filter((line, n) => line !== linesBefore[n]);
    assert.equal(changed.length, 1, `changed lines:\n${changed.join('\n')}`);
    assert.match(changed[0], /ersion": "999\.0\.0",?$/);
  });
}
