import { expect, test } from '@playwright/test';
import { needs } from '@tai42/e2e-playwright-target';

test('each need becomes a tag beside the tag of a test that declares', () => {
  expect(needs('kind:storage:local', 'off:accounts', 'mutable', 'helper:llm')).toEqual([
    '@needs',
    '@need:kind:storage:local',
    '@need:off:accounts',
    '@need:mutable',
    '@need:helper:llm',
  ]);
});

test('a test that needs nothing beyond the page and the key still declares', () => {
  expect(needs()).toEqual(['@needs']);
});

for (const need of [
  'nonesuch',
  'kind',
  'kind:',
  'off:',
  'off:storage:local',
  'mutable:much',
  'constructor',
]) {
  test(`"${need}" is refused`, () => {
    expect(() => needs('mutable', need)).toThrow(`unknown need(s) ${need};`);
  });
}
