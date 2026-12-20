import { needs, test } from '../../tests/needs';

test.describe('', { tag: needs('kind:storage') }, () => {
  test('met', () => {});
  test.describe('', { tag: needs('mutable') }, () => {
    test('unprovided', () => {});
  });
  test.describe('', { tag: needs('kind:accounts') }, () => {
    test('kind off', () => {});
  });
});

test.describe('', { tag: needs('process') }, () => {
  test('built only', () => {});
});

test('undeclared', () => {});
